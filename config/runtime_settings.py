import json
import os
from typing import Any, Dict

STREAM_MODES = ("retry", "stream")

DEFAULTS: Dict[str, Any] = {
    "stream_mode": "retry",
    "rate_limit_rpm": 0,
    "rate_limit_max_wait_sec": 120,
    "codex_context_window": 0,
}

_LIMITS = {
    "rate_limit_rpm": (0, 100000),
    "rate_limit_max_wait_sec": (0, 3600),
    "codex_context_window": (0, 10_000_000),
}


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


def _coerce(raw: Any) -> Dict[str, Any]:
    """Validate a stored `runtime` block, falling back to defaults for anything odd."""
    runtime = dict(DEFAULTS)
    if not isinstance(raw, dict):
        return runtime
    if raw.get("stream_mode") in STREAM_MODES:
        runtime["stream_mode"] = raw["stream_mode"]
    for name, (low, high) in _LIMITS.items():
        value = raw.get(name, DEFAULTS[name])
        if isinstance(value, bool):
            continue
        try:
            number = int(value)
        except (TypeError, ValueError):
            continue
        runtime[name] = max(low, min(high, number))
    return runtime


def get_runtime() -> Dict[str, Any]:
    return _coerce(_read_config().get("runtime"))


def set_runtime(patch: Dict[str, Any]) -> Dict[str, Any]:
    """Merge `patch` into the stored runtime settings. Raises ValueError on bad input."""
    updates: Dict[str, Any] = {}
    if "stream_mode" in patch:
        mode = patch["stream_mode"]
        if mode not in STREAM_MODES:
            raise ValueError(f"stream_mode must be one of {', '.join(STREAM_MODES)}")
        updates["stream_mode"] = mode
    for name, (low, high) in _LIMITS.items():
        if name not in patch:
            continue
        value = patch[name]
        if isinstance(value, bool) or not isinstance(value, int):
            raise ValueError(f"{name} must be an integer")
        if not low <= value <= high:
            raise ValueError(f"{name} must be between {low} and {high}")
        if name == "codex_context_window" and value != 0 and value < 1000:
            raise ValueError("codex_context_window must be 0 (unset) or at least 1000")
        updates[name] = value
    data = _read_config()
    runtime = _coerce(data.get("runtime"))
    runtime.update(updates)
    data["runtime"] = runtime
    _write_config(data)
    return runtime
