import re
from typing import Any, Dict, Optional

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

from config import notifications, workspace
from config import secrets as secrets_store
from config import runtime_settings, image_limits
from config.codex_config import (
    codex_configured,
    remove_codex_env_var,
    sync_codex_context_window,
    uninstall_codex_config,
)
from config.custom_providers import get_api_key_for_provider, load_custom_providers
from proxy.server_helpers import (
    IDE_DEFINITIONS,
    claude_code_configured,
    uninstall_claude_code,
    uninstall_ide_settings,
)

router = APIRouter()

BUILTIN_LABELS = {
    "openrouter": "OpenRouter",
    "deepseek": "DeepSeek",
    "google": "Google AI Studio",
    "commandcode": "Command Code",
}

BASE_URL_LABELS = {
    "openrouter": "OpenRouter",
    "deepseek_anthropic": "DeepSeek (Anthropic)",
    "deepseek_openai": "DeepSeek (OpenAI)",
    "google": "Google AI Studio",
    "commandcode": "Command Code",
}


class KeyValue(BaseModel):
    value: str


class BaseUrlValue(BaseModel):
    value: str


class RuntimeValue(BaseModel):
    stream_mode: str
    rate_limit_rpm: int
    rate_limit_max_wait_sec: int
    codex_context_window: int = 0


class ImageLimitValue(BaseModel):
    enable: bool
    max_images: int
    keep_recent: int
    placeholder: bool
    max_bytes: Optional[int] = None
    routes: Dict[str, Dict[str, Any]] = {}


class NotificationValue(BaseModel):
    enabled: bool = True
    sound: str = "default"


class AllowedRootsValue(BaseModel):
    allowed_roots: list[str] = []


class NotificationTestValue(BaseModel):
    sound: Optional[str] = None


class SoundUpload(BaseModel):
    filename: str
    data_base64: str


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
        "runtime": runtime_settings.get_runtime(),
        "notifications": notifications.get_settings(),
        "image_limits": image_limits.get_limits(),
        "allowed_roots": workspace.resolved_allowed_roots(),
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


@router.put("/api/settings/runtime")
async def set_runtime(body: RuntimeValue):
    previous_window = int(runtime_settings.get_runtime().get("codex_context_window") or 0)
    try:
        runtime_settings.set_runtime({
            "stream_mode": body.stream_mode,
            "rate_limit_rpm": body.rate_limit_rpm,
            "rate_limit_max_wait_sec": body.rate_limit_max_wait_sec,
            "codex_context_window": body.codex_context_window,
        })
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    if codex_configured():
        sync_codex_context_window(
            body.codex_context_window if body.codex_context_window > 0 else None,
            clear=(body.codex_context_window == 0 and previous_window > 0),
        )
    return _settings_dto()


@router.put("/api/settings/notifications")
async def set_notifications(body: NotificationValue):
    try:
        notifications.set_settings(body.enabled, body.sound)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return _settings_dto()


@router.post("/api/settings/notifications/sound")
async def upload_notification_sound(body: SoundUpload):
    try:
        sound_id = notifications.save_uploaded_sound(body.filename, body.data_base64)
        current = notifications.get_settings()
        notifications.set_settings(current["enabled"], sound_id)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return _settings_dto()


@router.delete("/api/settings/notifications/sound/{name}")
async def delete_notification_sound(name: str):
    try:
        removed = notifications.delete_uploaded_sound(name)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    if not removed:
        raise HTTPException(status_code=404, detail=f"Sound '{name}' not found")
    return _settings_dto()


@router.post("/api/settings/notifications/test")
async def test_notification(body: NotificationTestValue | None = None):
    sound = body.sound if body and body.sound else None
    played = notifications.play(sound, force=True)
    return {"played": played}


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


@router.get("/api/allowed-roots")
async def get_allowed_roots():
    return {"allowed_roots": workspace.resolved_allowed_roots()}


@router.put("/api/allowed-roots")
async def put_allowed_roots(body: AllowedRootsValue):
    try:
        workspace.set_allowed_roots(body.allowed_roots)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return {"allowed_roots": workspace.resolved_allowed_roots()}


@router.put("/api/settings/allowed-roots")
async def set_allowed_roots_setting(body: AllowedRootsValue):
    try:
        workspace.set_allowed_roots(body.allowed_roots)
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
        ide = next((ide for ide in IDE_DEFINITIONS if ide["id"] == target), None)
        if not ide:
            raise HTTPException(status_code=404, detail=f"Unknown integration '{target}'")
        uninstall_ide_settings(ide["config_dir"])
    return _settings_dto()
