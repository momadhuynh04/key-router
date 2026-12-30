"""Cached model lists for every configured provider."""

from typing import Dict

import httpx

from config.logging import log_warn

_cached: Dict[str, list] = {}


def invalidate_available_models() -> None:
    global _cached
    _cached = {}


async def get_available_models(force: bool = False) -> Dict[str, list]:
    global _cached
    if _cached and not force:
        return _cached
    from provider.commandcode.adapter import FALLBACK_MODELS as COMMANDCODE_FALLBACK_MODELS

    models_data: Dict[str, list] = {
        "openrouter": [],
        "deepseekplatform": ["deepseek-chat", "deepseek-reasoner", "deepseek-coder"],
        "commandcode": list(COMMANDCODE_FALLBACK_MODELS),
    }
    from config.secrets import get_builtin_key, get_builtin_base_url

    try:
        openrouter_base = get_builtin_base_url("openrouter").rstrip("/")
        async with httpx.AsyncClient() as client:
            resp = await client.get(f"{openrouter_base}/v1/models", timeout=5.0)
            if resp.status_code == 200:
                data = resp.json()
                models_data["openrouter"] = [m["id"] for m in data.get("data", [])]
    except Exception as e:
        log_warn(f"Error fetching OpenRouter models: {e}")
        models_data["openrouter"] = ["qwen/qwen-turbo", "meta-llama/llama-3-8b-instruct"]
    try:
        deepseek_base = get_builtin_base_url("deepseek_openai").rstrip("/")
        async with httpx.AsyncClient() as client:
            resp = await client.get(
                f"{deepseek_base}/models",
                headers={"Authorization": f"Bearer {get_builtin_key('deepseek')}"},
                timeout=5.0,
            )
            if resp.status_code == 200:
                data = resp.json()
                models_data["deepseekplatform"] = [m["id"] for m in data.get("data", [])]
            else:
                models_data["deepseekplatform"] = ["deepseek-chat", "deepseek-reasoner"]
    except Exception as e:
        log_warn(f"Error fetching DeepSeek models: {e}")
        models_data["deepseekplatform"] = ["deepseek-chat", "deepseek-reasoner", "deepseek-coder"]
    try:
        google_api_key = get_builtin_key("google")
        if google_api_key:
            google_base = get_builtin_base_url("google").rstrip("/")
            async with httpx.AsyncClient() as client:
                resp = await client.get(f"{google_base}/models?key={google_api_key}", timeout=5.0)
                if resp.status_code == 200:
                    data = resp.json()
                    ids = []
                    for m in data.get("models", []):
                        methods = m.get("supportedGenerationMethods") or []
                        if "generateContent" in methods:
                            mid = m.get("name", "")
                            if mid.startswith("models/"):
                                mid = mid[len("models/"):]
                            if mid:
                                ids.append(mid)
                    if ids:
                        models_data["googleaistudio"] = ids
        if "googleaistudio" not in models_data:
            models_data["googleaistudio"] = [
                "gemini-2.0-flash", "gemini-1.5-pro", "gemini-1.5-flash", "gemini-2.5-flash",
            ]
    except Exception as e:
        log_warn(f"Error fetching Google models: {e}")
        models_data.setdefault("googleaistudio", [
            "gemini-2.0-flash", "gemini-1.5-pro", "gemini-1.5-flash", "gemini-2.5-flash",
        ])
    try:
        commandcode_key = get_builtin_key("commandcode")
        commandcode_base = get_builtin_base_url("commandcode").rstrip("/")
        if commandcode_key:
            async with httpx.AsyncClient() as client:
                resp = await client.get(
                    f"{commandcode_base}/models",
                    headers={"Authorization": f"Bearer {commandcode_key}"},
                    timeout=5.0,
                )
                if resp.status_code == 200:
                    ids = [
                        m["id"]
                        for m in resp.json().get("data", [])
                        if isinstance(m, dict) and m.get("id")
                    ]
                    if ids:
                        models_data["commandcode"] = sorted(set(ids))
    except Exception as e:
        log_warn(f"Error fetching Command Code models: {e}")
        models_data["commandcode"] = list(COMMANDCODE_FALLBACK_MODELS)
    try:
        from config.custom_providers import load_custom_providers as _load_cp

        for _pid, _spec in _load_cp().items():
            models_data[_pid] = [
                m.get("id")
                for m in (_spec.get("models") or [])
                if isinstance(m, dict) and m.get("id")
            ]
    except Exception:
        pass
    _cached = models_data
    return models_data
