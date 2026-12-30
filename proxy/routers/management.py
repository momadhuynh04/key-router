import asyncio
import datetime
import json
import os
import platform
import shutil
import subprocess
import sys
import urllib.parse
from typing import Dict, Optional

import httpx
from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

from config.available_models import get_available_models as _available_models, invalidate_available_models
from config import client_models
from config.logging import log_warn
from config.model_map import model_mapper
from config.recent_dirs import add_recent_dir, load_recent_dirs
from config.runtime_settings import get_runtime
from config.codex_config import setup_codex_config, persist_codex_env_var, get_codex_config_path, DEFAULT_BASE_URL as CODEX_BASE_URL
import proxy.server_helpers as _helpers
from proxy.server_helpers import (
    IDE_DEFINITIONS,
    _save_ide_detection,
)

router = APIRouter()


class ModelMappingRequest(BaseModel):
    source_model: str
    target: str

class ClientIntegrationRequest(BaseModel):
    default_model: str = ""
    selected: list[str] = []

class RecentDirRequest(BaseModel):
    path: Optional[str] = None

class CodexSetupRequest(BaseModel):
    base_url: Optional[str] = None

class CustomModelSpec(BaseModel):
    id: str
    name: str
    reasoning: bool = False
    image: bool = False

class CustomProviderSpec(BaseModel):
    id: str
    display_name: str
    provider_api: str
    base_url: str
    api_key: str = ""
    headers: Optional[Dict[str, str]] = None
    models: list[CustomModelSpec]


@router.get("/api/health")
async def health_check():
    return {"status": "ok"}


@router.get("/api/ide-detect")
async def ide_detect():
    import proxy.server as _srv
    fn = getattr(_srv, "_detect_ides", _helpers._detect_ides)
    detected = await asyncio.to_thread(fn)
    if detected:
        _save_ide_detection(detected)
    return {"detected": detected}


@router.get("/api/ide-detect-refresh")
async def ide_detect_refresh():
    import proxy.server as _srv
    fn = getattr(_srv, "_detect_ides", _helpers._detect_ides)
    detected = await asyncio.to_thread(fn)
    _save_ide_detection(detected)
    return {"detected": detected}


@router.get("/api/models")
async def get_models():
    return {"mappings": model_mapper.get_all()}


def _display_home_path(path: str) -> str:
    home = os.path.expanduser("~").rstrip(os.sep)
    if path == home:
        return "~"
    prefix = home + os.sep
    if home and path.startswith(prefix):
        return "~/" + path[len(prefix):].replace(os.sep, "/")
    return path


def _ide_by_id(client_id: str):
    return next((ide for ide in IDE_DEFINITIONS if ide["id"] == client_id), None)


def _ide_status(ide: Dict) -> Dict:
    path = _helpers._get_ide_settings_path(ide["config_dir"])
    installed = getattr(_helpers, "ide_installed", lambda _ide: True)(ide)
    configured = getattr(_helpers, "ide_configured", lambda _dir: False)(ide["config_dir"])
    return {
        "installed": bool(installed),
        "configured": bool(configured),
        "config_path": _display_home_path(path),
    }


def _client_status(client: str) -> Dict:
    if client == "claude":
        configured = _helpers.claude_code_configured()
        path = _display_home_path(_helpers.claude_settings_path())
    else:
        from config.codex_config import codex_configured, get_codex_config_path

        configured = codex_configured()
        path = _display_home_path(get_codex_config_path())
    installed = getattr(_helpers, "client_installed", lambda _id: True)(client)
    return {"installed": bool(installed), "configured": configured, "config_path": path}


def _client_integration_state() -> Dict:
    shared = client_models.get_shared_config()
    return {
        "default_model": shared["default_model"],
        "selected": shared["selected"],
        "claude": _client_status("claude"),
        "codex": _client_status("codex"),
        "ides": {ide["id"]: _ide_status(ide) for ide in IDE_DEFINITIONS},
    }


@router.get("/api/client-integration")
async def get_client_integration():
    return _client_integration_state()


@router.put("/api/client-integration")
async def update_client_integration(request: ClientIntegrationRequest):
    try:
        client_models.save_shared_config(request.default_model, request.selected)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    _helpers.sync_claude_model_display(force_default=True)
    from config.codex_config import sync_codex_model_catalog

    sync_codex_model_catalog(force_default=True)
    return _client_integration_state()


@router.post("/api/client-integration/{client}/sync")
async def sync_client_integration(client: str):
    if client in client_models.CLIENTS:
        if client == "claude":
            changed = _helpers.sync_claude_model_display(force_default=False)
        else:
            from config.codex_config import sync_codex_model_catalog

            changed = sync_codex_model_catalog(force_default=False)
        return {"changed": bool(changed), **_client_integration_state()}
    ide = _ide_by_id(client)
    if not ide:
        raise HTTPException(status_code=404, detail=f"Unknown client '{client}'")
    changed = _helpers.sync_ide_settings(ide["config_dir"])
    return {"changed": bool(changed), **_client_integration_state()}


@router.post("/api/client-integration/{client}/connect")
async def connect_client_integration(client: str):
    if client in client_models.CLIENTS:
        label = "Claude Code" if client == "claude" else "Codex"
        installed = getattr(_helpers, "client_installed", lambda _id: True)(client)
        if not installed:
            raise HTTPException(status_code=400, detail=f"{label} is not installed on this machine.")
        if client == "claude":
            changed = _helpers.setup_claude_code()
        else:
            changed = setup_codex_config(context_window=get_runtime()["codex_context_window"])
            persist_codex_env_var()
        return {"changed": bool(changed), **_client_integration_state()}
    ide = _ide_by_id(client)
    if not ide:
        raise HTTPException(status_code=404, detail=f"Unknown client '{client}'")
    if not _helpers.ide_installed(ide):
        raise HTTPException(status_code=400, detail=f"{ide['name']} is not installed on this machine.")
    changed = _helpers._setup_ide_settings(ide["config_dir"])
    return {"changed": bool(changed), **_client_integration_state()}


@router.get("/api/clients-detect")
async def clients_detect():
    """Unified detection for CLI clients (Claude Code, Codex) and supported IDEs."""
    import proxy.server as _srv

    detect_clients_fn = getattr(_srv, "_detect_clients", _helpers._detect_clients)
    detect_ides_fn = getattr(_srv, "_detect_ides", _helpers._detect_ides)
    clients, ides = await asyncio.gather(
        asyncio.to_thread(detect_clients_fn),
        asyncio.to_thread(detect_ides_fn),
    )
    _helpers._save_all_detection(clients, ides)
    return {"clients": clients, "ides": ides}


@router.get("/api/claude-detect")
async def claude_detect():
    import proxy.server as _srv

    fn = getattr(_srv, "_detect_client", _helpers._detect_client)
    detected = await asyncio.to_thread(fn, "claude")
    _helpers._save_client_detection("claude", detected)
    return {"detected": detected}


@router.get("/api/codex-detect")
async def codex_detect():
    import proxy.server as _srv

    fn = getattr(_srv, "_detect_client", _helpers._detect_client)
    detected = await asyncio.to_thread(fn, "codex")
    _helpers._save_client_detection("codex", detected)
    return {"detected": detected}


@router.get("/api/available-models")
async def available_models(force: bool = False):
    return await _available_models(force=force)


@router.get("/api/custom-providers")
async def list_custom_providers():
    from config.custom_providers import get_masked_providers
    return {"providers": get_masked_providers()}


@router.post("/api/custom-providers")
async def create_custom_provider(request: CustomProviderSpec):
    from config.custom_providers import (
        get_api_key_for_provider,
        get_masked_providers,
        load_custom_providers,
        save_custom_providers,
        validate_spec,
    )
    from config.secrets import set_custom_key

    provider_id = request.id.strip().lower()
    existing = load_custom_providers().get(provider_id)
    spec = {
        "id": provider_id,
        "display_name": request.display_name.strip(),
        "provider_api": request.provider_api,
        "base_url": request.base_url.strip().rstrip("/"),
        "headers": request.headers or {},
        "models": [m.model_dump() for m in request.models],
    }
    try:
        validate_spec(spec)
    except ValueError as ve:
        raise HTTPException(status_code=400, detail=str(ve))

    api_key = (request.api_key or "").strip()
    existing_key = get_api_key_for_provider(existing) if existing else ""
    has_headers = any(k.strip() and v.strip() for k, v in spec["headers"].items())
    if not api_key and not existing_key and not has_headers:
        raise HTTPException(status_code=400, detail="API key (or auth headers) is required")

    providers = dict(load_custom_providers())
    providers[provider_id] = spec
    save_custom_providers(providers)
    if api_key:
        set_custom_key(provider_id, api_key)
    invalidate_available_models()
    return {"status": "success", "providers": get_masked_providers()}


@router.delete("/api/custom-providers/{provider_id}")
async def delete_custom_provider(provider_id: str):
    from config.custom_providers import delete_provider, load_custom_providers, get_masked_providers
    from config.secrets import delete_custom_key

    providers = load_custom_providers()
    if provider_id not in providers:
        raise HTTPException(status_code=404, detail=f"Provider '{provider_id}' not found")
    prefix = f"{provider_id}/"
    blocking = [f"{src} → {tgt}" for src, tgt in model_mapper.get_all().items() if tgt.startswith(prefix)]
    if blocking:
        raise HTTPException(
            status_code=409,
            detail=(
                f"Provider '{provider_id}' is still used by routes: {', '.join(blocking)}. "
                "Remove or repoint those routes first."
            ),
        )
    delete_provider(provider_id)
    delete_custom_key(provider_id)
    invalidate_available_models()
    return {"status": "success", "providers": get_masked_providers(), "orphaned_mappings": []}


@router.get("/api/custom-providers/{provider_id}/models")
async def fetch_custom_provider_models(provider_id: str):
    from config.custom_providers import load_custom_providers, models_headers
    spec = load_custom_providers().get(provider_id)
    if not spec:
        raise HTTPException(status_code=404, detail=f"Provider '{provider_id}' not found")
    headers = models_headers(spec)
    base = spec.get("base_url", "").rstrip("/")
    candidates = [f"{base}/models", f"{base}/v1/models"] if not base.endswith("/models") else [base]
    for url in candidates:
        try:
            async with httpx.AsyncClient() as client:
                resp = await client.get(url, headers=headers, timeout=5.0)
                if resp.status_code == 200:
                    data = resp.json()
                    if isinstance(data.get("data"), list):
                        ids = [m.get("id") for m in data["data"] if isinstance(m, dict) and m.get("id")]
                        return {"ids": ids}
                    if isinstance(data, list):
                        return {"ids": [str(x) for x in data]}
        except Exception:
            continue
    return {"ids": []}


@router.post("/api/models")
async def update_model(request: ModelMappingRequest):
    model_mapper.set_mapping(request.source_model, request.target)
    try:
        from config.codex_config import codex_configured, sync_codex_model_catalog
        if codex_configured():
            sync_codex_model_catalog()
    except Exception as e:
        log_warn(f"[!] Could not refresh Codex model catalog: {e}")
    try:
        _helpers.sync_claude_model_display()
    except Exception as e:
        log_warn(f"[!] Could not refresh Claude Code model label: {e}")
    return {"status": "success", "mappings": model_mapper.get_all()}


def _remember_recent_dir(path: Optional[str]) -> None:
    if path and os.path.isdir(path):
        add_recent_dir(path)


@router.get("/api/recent-dirs")
async def get_recent_dirs():
    return {"dirs": load_recent_dirs()}


@router.post("/api/recent-dirs")
async def remember_recent_dir(request: RecentDirRequest):
    if not request.path or not request.path.strip():
        raise HTTPException(status_code=400, detail="Folder path is required.")
    resolved = os.path.abspath(os.path.expanduser(request.path.strip()))
    if not os.path.isdir(resolved):
        raise HTTPException(status_code=400, detail="Folder does not exist.")
    _remember_recent_dir(resolved)
    return {"dirs": load_recent_dirs()}


@router.post("/api/codex-setup")
async def codex_setup(request: CodexSetupRequest | None = None):
    base_url = (request.base_url if request and request.base_url else CODEX_BASE_URL)
    changed = setup_codex_config(
        base_url=base_url,
        context_window=get_runtime()["codex_context_window"],
    )
    persisted = persist_codex_env_var()
    return {
        "status": "success",
        "configured": changed,
        "config_path": get_codex_config_path(),
        "base_url": base_url,
        "env_persisted": persisted
    }


@router.get("/api/browse-folder")
async def browse_folder():
    try:
        system = platform.system()
        def _run_linux_picker():
            for picker in ["zenity", "kdialog", "yad"]:
                if shutil.which(picker):
                    try:
                        if picker == "zenity":
                            cmd = [picker, "--file-selection", "--directory", "--title=Select Project Folder"]
                        elif picker == "yad":
                            cmd = [picker, "--file-selection", "--directory", "--title=Select Project Folder"]
                        else:
                            cmd = [picker, "--getexistingdirectory", "--title=Select Project Folder"]
                        result = subprocess.run(cmd, capture_output=True, text=True, timeout=30)
                        path = result.stdout.strip()
                        if path:
                            return path
                    except Exception:
                        pass
            return None
        def _run_win_picker():
            try:
                import tkinter as tk
                from tkinter import filedialog
                root = tk.Tk()
                root.withdraw()
                root.attributes('-topmost', True)
                path = filedialog.askdirectory(parent=root, title="Select Project Folder")
                root.destroy()
                return path if path else None
            except Exception:
                return None
        def _run_tkinter_picker():
            script = '''
import tkinter as tk
from tkinter import filedialog
root = tk.Tk()
root.withdraw()
root.attributes('-topmost', True)
print(filedialog.askdirectory(parent=root, title="Select Project Folder"))
'''
            try:
                result = subprocess.run([sys.executable, "-c", script], capture_output=True, text=True, timeout=30)
                return result.stdout.strip()
            except Exception:
                return None
        if system == "Linux":
            path = await asyncio.to_thread(_run_linux_picker)
            if path:
                return {"path": path}
        if system == "Windows":
            path = await asyncio.to_thread(_run_win_picker)
            if path:
                return {"path": path}
        path = await asyncio.to_thread(_run_tkinter_picker)
        if path:
            return {"path": path}
    except Exception:
        pass
    return {"path": ""}


@router.api_route("/api/hello", methods=["GET", "HEAD"])
async def api_hello():
    return {"message": "key-router proxy is running"}
