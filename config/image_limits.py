"""Per-request image budget stored in ``config.json::image_limits``.

Upstreams cap how many images one request may carry, and long agent sessions
accumulate screenshots in their history until the request is rejected with
HTTP 400. This module holds the knob the proxy uses to prune old images; it is
read per request, so dashboard changes apply without a restart.

``routes`` holds per-route overrides keyed by ModelMapper route key
(``claude``, ``codex``, an exact model key, or a custom provider id).
"""

import json
import os
from typing import Any, Dict, Optional

DEFAULTS: Dict[str, Any] = {
    "enable": True,
    "max_images": 100,
    "keep_recent": 1,
    "placeholder": True,
    "max_bytes": 28_000_000,
    "routes": {},
}

MAX_IMAGES_LIMIT = 1000
MAX_KEEP_RECENT = 50
MAX_BYTES_LIMIT = 200_000_000
ROUTE_KEYS = ("enable", "max_images", "keep_recent", "placeholder", "max_bytes")


def _get_config_path() -> str:
    base_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    return os.path.join(base_dir, "config.json")


def _read_config() -> dict:
    path = _get_config_path()
    if not os.path.exists(path):
        return {}
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, json.JSONDecodeError):
        return {}
    return data if isinstance(data, dict) else {}


def _write_config(data: dict) -> None:
    path = _get_config_path()
    tmp_path = path + ".tmp"
    with open(tmp_path, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2)
        f.write("\n")
    os.replace(tmp_path, path)


def _bounded(value: Any, high: int) -> Optional[int]:
    if isinstance(value, bool):
        return None
    try:
        number = int(value)
    except (TypeError, ValueError):
        return None
    return max(1, min(high, number))


def _coerce_route(raw: Any) -> Dict[str, Any]:
    route: Dict[str, Any] = {}
    if not isinstance(raw, dict):
        return route
    for name in ("enable", "placeholder"):
        if isinstance(raw.get(name), bool):
            route[name] = raw[name]
    for name, high in (
        ("max_images", MAX_IMAGES_LIMIT),
        ("keep_recent", MAX_KEEP_RECENT),
        ("max_bytes", MAX_BYTES_LIMIT),
    ):
        number = _bounded(raw.get(name), high)
        if number is not None:
            route[name] = number
    return route


def _coerce(raw: Any) -> Dict[str, Any]:
    """Validate a stored block, falling back to defaults for anything odd."""
    limits = dict(DEFAULTS)
    limits["routes"] = {}
    if not isinstance(raw, dict):
        return limits
    for name in ("enable", "placeholder"):
        if isinstance(raw.get(name), bool):
            limits[name] = raw[name]
    for name, high in (
        ("max_images", MAX_IMAGES_LIMIT),
        ("keep_recent", MAX_KEEP_RECENT),
        ("max_bytes", MAX_BYTES_LIMIT),
    ):
        number = _bounded(raw.get(name, DEFAULTS[name]), high)
        if number is not None:
            limits[name] = number
    routes = raw.get("routes")
    if isinstance(routes, dict):
        for key, spec in routes.items():
            if isinstance(key, str) and key.strip():
                limits["routes"][key.strip()] = _coerce_route(spec)
    return limits


def get_limits() -> Dict[str, Any]:
    return _coerce(_read_config().get("image_limits"))


def limits_for(route_key: str) -> Dict[str, Any]:
    """Global limits with the per-route override applied (if one is configured)."""
    limits = get_limits()
    override = limits["routes"].get(route_key or "")
    if override:
        merged = {key: value for key, value in limits.items() if key != "routes"}
        merged.update(override)
        merged["routes"] = limits["routes"]
        return merged
    return limits


def set_limits(patch: Dict[str, Any]) -> Dict[str, Any]:
    """Merge ``patch`` into the stored image limits. Raises ValueError on bad input."""
    if not isinstance(patch, dict):
        raise ValueError("image limits must be an object")
    updates: Dict[str, Any] = {}
    for name in ("enable", "placeholder"):
        if name not in patch:
            continue
        value = patch[name]
        if not isinstance(value, bool):
            raise ValueError(f"{name} must be true or false")
        updates[name] = value
    for name, high in (
        ("max_images", MAX_IMAGES_LIMIT),
        ("keep_recent", MAX_KEEP_RECENT),
        ("max_bytes", MAX_BYTES_LIMIT),
    ):
        if name not in patch:
            continue
        value = patch[name]
        if isinstance(value, bool) or not isinstance(value, int):
            raise ValueError(f"{name} must be an integer")
        if not 1 <= value <= high:
            raise ValueError(f"{name} must be between 1 and {high}")
        updates[name] = value
    if "routes" in patch:
        routes = patch["routes"]
        if not isinstance(routes, dict):
            raise ValueError("routes must be an object")
        clean: Dict[str, Any] = {}
        for key, spec in routes.items():
            if not isinstance(key, str) or not key.strip():
                raise ValueError("route keys must be non-empty strings")
            if not isinstance(spec, dict):
                raise ValueError(f"route '{key}' must be an object")
            unknown = set(spec) - set(ROUTE_KEYS)
            if unknown:
                raise ValueError(f"route '{key}' has unknown keys: {', '.join(sorted(unknown))}")
            clean[key.strip()] = _coerce_route(spec)
        updates["routes"] = clean

    data = _read_config()
    limits = _coerce(data.get("image_limits"))
    limits.update(updates)
    data["image_limits"] = limits
    _write_config(data)
    return limits
