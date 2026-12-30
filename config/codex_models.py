"""Build the managed Codex model catalog for key-router routes.

Codex ignores `response.model` and the `openai-model` header for display (a
mismatched header even triggers its "high-risk cyber activity" warning); the
model picker/status renders `display_name` from the model catalog. key-router
therefore points `~/.codex/config.toml::model_catalog_json` at a generated
catalog whose entries mirror `config.json::model_mappings`, so a route like
`codex -> commandcode/deepseek/deepseek-v4.1-flash` is shown as
`deepseek-v4.1-flash (kr-commandcode)`.

Model metadata (tool mode, shell type, instruction template) is cloned from the
Codex cache in `models_cache.json` when available so Codex keeps its normal
tools and system instructions. A small built-in template covers fresh installs.
"""

import copy
import json
import os
import re
import tempfile
from typing import Any, Dict, List, Optional, Tuple

CATALOG_FILENAME = "key-router-models.json"
MODELS_CACHE_FILENAME = "models_cache.json"
CODEX_FAMILY_RE = re.compile(r"\b(gpt|codex|o[134])\b")

FALLBACK_INSTRUCTIONS = (
    "You are Codex, a coding agent working with the user in their workspace. "
    "Use the available tools to inspect files, edit code, and run commands. "
    "Be concise and complete the user's task."
)

FALLBACK_MODEL_TEMPLATE: Dict[str, Any] = {
    "slug": "codex",
    "display_name": "key-router",
    "description": "Routed via key-router",
    "default_reasoning_level": "medium",
    "supported_reasoning_levels": [
        {"effort": "low", "description": "Fast responses with lighter reasoning"},
        {"effort": "medium", "description": "Balances speed and reasoning depth"},
        {"effort": "high", "description": "Greater reasoning depth for complex problems"},
    ],
    "shell_type": "unified_exec",
    "visibility": "list",
    "supported_in_api": True,
    "priority": 0,
    "additional_speed_tiers": [],
    "service_tiers": [],
    "availability_nux": None,
    "upgrade": None,
    "model_messages": {"instructions_template": FALLBACK_INSTRUCTIONS},
    "include_skills_usage_instructions": False,
    "include_plugin_usage_instructions": False,
    "include_apps_usage_instructions": False,
    "support_verbosity": True,
    "default_verbosity": "low",
    "apply_patch_tool_type": "freeform",
    "web_search_tool_type": "text_and_image",
    "supports_search_tool": False,
    "supports_parallel_tool_calls": True,
    "prefer_websockets": False,
    "truncation_policy": {"mode": "tokens", "limit": 10000},
    "input_modalities": ["text", "image"],
    "supports_image_detail_original": True,
    "context_window": 272000,
    "max_context_window": 872000,
    "experimental_supported_tools": [],
    "tool_mode": None,
    "use_responses_lite": False,
    "default_reasoning_summary": "none",
    "multi_agent_version": "v2",
}


def get_codex_catalog_path(config_path: str) -> str:
    return os.path.join(os.path.dirname(os.path.abspath(config_path)), CATALOG_FILENAME)


def get_codex_cache_path(config_path: Optional[str] = None) -> str:
    if config_path:
        return os.path.join(os.path.dirname(os.path.abspath(config_path)), MODELS_CACHE_FILENAME)
    return os.path.join(os.path.expanduser("~"), ".codex", MODELS_CACHE_FILENAME)


def route_display_name(target: str) -> str:
    """`provider/model/path` -> `model (kr-provider)`, e.g.
    `commandcode/deepseek/deepseek-v4.1-flash` -> `deepseek-v4.1-flash (kr-commandcode)`.
    """
    target = (target or "").strip()
    if "/" not in target:
        return target
    provider, model = target.split("/", 1)
    short = model.rsplit("/", 1)[-1].strip() or model.strip()
    if not short:
        return target
    return f"{short} (kr-{provider})" if provider else short


def _has_instructions(model: Dict[str, Any]) -> bool:
    base = model.get("base_instructions")
    if isinstance(base, str) and base.strip():
        return True
    messages = model.get("model_messages")
    if isinstance(messages, dict):
        template = messages.get("instructions_template")
        if isinstance(template, str) and template.strip():
            return True
    return False


def load_base_model_template(cache_path: Optional[str] = None) -> Dict[str, Any]:
    """Clone a catalog entry from Codex's own models cache, or use the fallback."""
    path = cache_path or get_codex_cache_path()
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, dict):
            models = data.get("models") or []
        elif isinstance(data, list):
            models = data
        else:
            models = []
        candidates = [
            model for model in models
            if isinstance(model, dict) and model.get("slug") and _has_instructions(model)
        ]
        candidates.sort(key=lambda model: (
            0 if model.get("visibility") == "list" else 1,
            model.get("priority") if isinstance(model.get("priority"), int) else 999,
        ))
        if candidates:
            return copy.deepcopy(candidates[0])
    except (OSError, ValueError, TypeError):
        pass
    return copy.deepcopy(FALLBACK_MODEL_TEMPLATE)


def _primary_mapping(
    model_slug: Optional[str], mappings: Dict[str, str]
) -> Tuple[str, str]:
    slug = (model_slug or "").strip()
    if slug and slug != "claude" and slug in mappings and mappings[slug]:
        return slug, mappings[slug]
    if slug and CODEX_FAMILY_RE.search(slug.lower()) and mappings.get("codex"):
        return slug, mappings["codex"]
    if mappings.get("codex"):
        return "codex", mappings["codex"]
    for key, target in mappings.items():
        if key != "claude" and target:
            return key, target
    for key, target in mappings.items():
        if target:
            return key, target
    return "codex", ""


def build_model_catalog(
    mappings: Optional[Dict[str, str]] = None,
    model_slug: Optional[str] = None,
    context_window: int = 0,
    cache_path: Optional[str] = None,
    exposed_models: Optional[List[str]] = None,
) -> Dict[str, Any]:
    mappings = dict(mappings or {})
    template = load_base_model_template(cache_path)
    routes: List[tuple[str, str]] = []
    if exposed_models:
        seen_targets = set()
        for raw_target in exposed_models:
            target = str(raw_target or "").strip()
            if not target or target in seen_targets:
                continue
            routes.append((target, target))
            seen_targets.add(target)
        primary_slug = routes[0][0] if routes else ""
    else:
        primary_slug, primary_target = _primary_mapping(model_slug, mappings)
        seen_targets = set()
        if primary_target:
            routes.append((primary_slug, primary_target))
            seen_targets.add(primary_target)

        for key, target in mappings.items():
            if not target or key == "claude" or key == primary_slug:
                continue
            if target in seen_targets:
                continue
            routes.append((key, target))
            seen_targets.add(target)

    if not routes:
        routes.append(("codex", ""))

    models: List[Dict[str, Any]] = []
    for index, (key, target) in enumerate(routes):
        model = copy.deepcopy(template)
        for field in ("minimal_client_version", "model_etag", "available_in_plans"):
            model.pop(field, None)
        model["slug"] = key
        if target:
            model["display_name"] = route_display_name(target)
            model["description"] = (
                f"key-router model '{key}'"
                if exposed_models else
                f"key-router route '{key}' -> {target}"
            )
        else:
            model["display_name"] = "key-router (no route)"
            model["description"] = "Add a codex model in key-router"
        model["priority"] = index
        model["visibility"] = "list"
        model["supported_in_api"] = True
        model["upgrade"] = None
        model["availability_nux"] = None
        model["additional_speed_tiers"] = []
        model["service_tiers"] = []
        model["default_service_tier"] = None
        # Non-OpenAI models routed via key-router are not trained on OpenAI's
        # proprietary `code_mode_only` V8 JS isolate (`custom exec` Lark grammar)
        # or `use_responses_lite` / WebSocket transport. Force standard top-level
        # JSON tools (`exec_command`, `write_stdin`, `view_image`, etc.) + HTTP SSE.
        model["tool_mode"] = None
        model["use_responses_lite"] = False
        model["prefer_websockets"] = False
        model["supports_search_tool"] = False
        if context_window and int(context_window) > 0:
            limit = int(context_window)
            model["context_window"] = limit
            max_limit = model.get("max_context_window")
            if not isinstance(max_limit, (int, float)) or max_limit < limit:
                model["max_context_window"] = limit
        models.append(model)

    return {"models": models}


def write_model_catalog(path: str, catalog: Dict[str, Any]) -> bool:
    """Write the catalog atomically; returns False when the content is unchanged."""
    content = json.dumps(catalog, indent=2) + "\n"
    try:
        with open(path, "r", encoding="utf-8") as f:
            if f.read() == content:
                return False
    except OSError:
        pass
    parent = os.path.dirname(path) or "."
    os.makedirs(parent, exist_ok=True)
    fd, tmp_path = tempfile.mkstemp(prefix=".catalog-", suffix=".tmp", dir=parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(content)
        os.replace(tmp_path, path)
    except Exception:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        raise
    return True
