import re
from typing import Any, Dict, Optional

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

from config import secrets as secrets_store
from config import runtime_settings, image_limits
from config.codex_config import codex_configured, remove_codex_env_var, uninstall_codex_config
from config.custom_providers import get_api_key_for_provider, load_custom_providers
from proxy import websearch
from proxy.server_helpers import claude_code_configured, uninstall_claude_code

router = APIRouter()

BUILTIN_LABELS = {
    "openrouter": "OpenRouter",
    "deepseek": "DeepSeek",
    "google": "Google AI Studio",
}

BASE_URL_LABELS = {
    "openrouter": "OpenRouter",
    "deepseek_anthropic": "DeepSeek (Anthropic)",
    "deepseek_openai": "DeepSeek (OpenAI)",
    "google": "Google AI Studio",
}


class KeyValue(BaseModel):
    value: str


class BaseUrlValue(BaseModel):
    value: str


class WebSearchValue(BaseModel):
    value: str


class RuntimeValue(BaseModel):
    stream_mode: str
    rate_limit_rpm: int
    rate_limit_max_wait_sec: int


class ImageLimitValue(BaseModel):
    enable: bool
    max_images: int
    keep_recent: int
    placeholder: bool
    max_bytes: Optional[int] = None
    routes: Dict[str, Dict[str, Any]] = {}


def _settings_dto() -> Dict[str, Any]:
    values = secrets_store.load_secrets()

    keys = []
    for name in secrets_store.BUILTIN_KEYS:
        value = secrets_store.get_builtin_key(name)
        keys.append({
            "scope": "builtin",
            "id": name,
            "label": BUILTIN_LABELS.get(name, name),
            "has_key": bool(value),
            "preview": secrets_store.mask_secret(value),
            "source": secrets_store.builtin_key_source(name),
        })

    for pid, spec in load_custom_providers().items():
        value = get_api_key_for_provider(spec)
        keys.append({
            "scope": "custom",
            "id": pid,
            "label": spec.get("display_name") or pid,
            "has_key": bool(value),
            "preview": secrets_store.mask_secret(value),
            "source": "json" if value else "missing",
        })

    base_urls = []
    for name, default in secrets_store.BUILTIN_BASE_URLS.items():
        base_urls.append({
            "id": name,
            "label": BASE_URL_LABELS.get(name, name),
            "value": secrets_store.get_builtin_base_url(name),
            "default": default,
            "source": "json" if values["base_urls"].get(name) else "default",
        })

    return {
        "keys": keys,
        "base_urls": base_urls,
        "web_search": {"searxng_url": secrets_store.get_searxng_url()},
        "runtime": runtime_settings.get_runtime(),
        "image_limits": image_limits.get_limits(),
        "integrations": {
            "claude_code": {"configured": claude_code_configured()},
            "codex": {"configured": codex_configured()},
        },
        "secrets_path": "secrets.json",
    }


def _invalidate_caches() -> None:
    from proxy.routers.management import invalidate_available_models
    invalidate_available_models()


def _require_builtin(key_id: str) -> None:
    if key_id not in secrets_store.BUILTIN_KEYS:
        raise HTTPException(status_code=404, detail=f"Unknown built-in key '{key_id}'")


def _require_custom(key_id: str) -> None:
    if key_id not in load_custom_providers():
        raise HTTPException(status_code=404, detail=f"Provider '{key_id}' not found")


@router.get("/api/settings")
async def get_settings():
    return _settings_dto()


@router.put("/api/settings/keys/{scope}/{key_id}")
async def set_api_key(scope: str, key_id: str, body: KeyValue):
    value = body.value.strip()
    if not value:
        raise HTTPException(status_code=400, detail="API key value is required")
    if scope == "builtin":
        _require_builtin(key_id)
        secrets_store.set_builtin_key(key_id, value)
    elif scope == "custom":
        _require_custom(key_id)
        secrets_store.set_custom_key(key_id, value)
    else:
        raise HTTPException(status_code=404, detail=f"Unknown key scope '{scope}'")
    _invalidate_caches()
    return _settings_dto()


@router.delete("/api/settings/keys/{scope}/{key_id}")
async def delete_api_key(scope: str, key_id: str):
    if scope == "builtin":
        _require_builtin(key_id)
        secrets_store.delete_builtin_key(key_id)
    elif scope == "custom":
        _require_custom(key_id)
        secrets_store.delete_custom_key(key_id)
    else:
        raise HTTPException(status_code=404, detail=f"Unknown key scope '{scope}'")
    _invalidate_caches()
    return _settings_dto()


@router.put("/api/settings/base-urls/{name}")
async def set_base_url(name: str, body: BaseUrlValue):
    if name not in secrets_store.BUILTIN_BASE_URLS:
        raise HTTPException(status_code=404, detail=f"Unknown base URL '{name}'")
    value = body.value.strip()
    if not re.match(r"^https?://\S+$", value):
        raise HTTPException(status_code=400, detail="Base URL must start with http:// or https://")
    secrets_store.set_builtin_base_url(name, value)
    _invalidate_caches()
    return _settings_dto()


@router.delete("/api/settings/base-urls/{name}")
async def reset_base_url(name: str):
    if name not in secrets_store.BUILTIN_BASE_URLS:
        raise HTTPException(status_code=404, detail=f"Unknown base URL '{name}'")
    secrets_store.reset_builtin_base_url(name)
    _invalidate_caches()
    return _settings_dto()


@router.put("/api/settings/web-search")
async def set_web_search(body: WebSearchValue):
    value = body.value.strip()
    if not re.match(r"^https?://\S+$", value):
        raise HTTPException(status_code=400, detail="SearXNG URL must start with http:// or https://")
    secrets_store.set_searxng_url(value)
    return _settings_dto()


@router.delete("/api/settings/web-search")
async def reset_web_search():
    secrets_store.delete_searxng_url()
    return _settings_dto()


@router.get("/api/settings/web-search/status")
async def web_search_status():
    """Probe the configured SearXNG instance so the dashboard can show it is live."""
    return await websearch.probe()


@router.put("/api/settings/runtime")
async def set_runtime(body: RuntimeValue):
    try:
        runtime_settings.set_runtime({
            "stream_mode": body.stream_mode,
            "rate_limit_rpm": body.rate_limit_rpm,
            "rate_limit_max_wait_sec": body.rate_limit_max_wait_sec,
        })
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return _settings_dto()


@router.put("/api/settings/image-limits")
async def set_image_limits(body: ImageLimitValue):
    try:
        patch = {
            "enable": body.enable,
            "max_images": body.max_images,
            "keep_recent": body.keep_recent,
            "placeholder": body.placeholder,
            "routes": body.routes,
        }
        if body.max_bytes is not None:
            patch["max_bytes"] = body.max_bytes
        image_limits.set_limits(patch)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return _settings_dto()


@router.delete("/api/settings/integrations/{target}")
async def uninstall_integration(target: str):
    """Point a client back at its own account instead of the proxy."""
    if target == "claude-code":
        uninstall_claude_code()
    elif target == "codex":
        uninstall_codex_config()
        remove_codex_env_var()
    else:
        raise HTTPException(status_code=404, detail=f"Unknown integration '{target}'")
    return _settings_dto()
