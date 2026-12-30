"""Workspace safety fence (`config.json::allowed_roots`).

Shared by project-scoped skills, the Test lab and personal tools. The value used
to live in `agents.json` alongside the retired agent bridge; a read fallback and
a startup migration keep existing installs working.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any, List

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _get_config_path() -> str:
    return os.path.join(BASE_DIR, "config.json")


def _legacy_agents_path() -> str:
    return os.path.join(BASE_DIR, "agents.json")


def _read_config() -> dict:
    from config.store import read_config

    data = read_config(_get_config_path())
    return data if isinstance(data, dict) else {}


def _write_config(data: dict) -> None:
    from config.store import write_config

    write_config(data, _get_config_path())


def _clean_roots(values: Any) -> List[str]:
    roots: List[str] = []
    if not isinstance(values, list):
        return roots
    for value in values:
        if not isinstance(value, str):
            continue
        item = value.strip()
        if not item:
            continue
        try:
            normalized = str(Path(item).expanduser().resolve())
        except OSError:
            normalized = item
        if normalized not in roots:
            roots.append(normalized)
    return roots


def _legacy_roots() -> List[str]:
    path = _legacy_agents_path()
    if not os.path.exists(path):
        return []
    try:
        raw = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return []
    return _clean_roots(raw.get("allowed_roots")) if isinstance(raw, dict) else []


def get_allowed_roots() -> List[str]:
    data = _read_config()
    if "allowed_roots" in data:
        return _clean_roots(data.get("allowed_roots"))
    return _legacy_roots()


def set_allowed_roots(roots: List[str]) -> List[str]:
    cleaned = _clean_roots(roots)
    data = _read_config()
    data["allowed_roots"] = cleaned
    _write_config(data)
    return cleaned


def migrate_legacy_agents_config() -> bool:
    """Copy `agents.json::allowed_roots` into `config.json` once, then leave it there."""
    data = _read_config()
    if "allowed_roots" in data:
        return False
    roots = _legacy_roots()
    if not roots:
        return False
    data["allowed_roots"] = roots
    _write_config(data)
    return True


def resolved_root_paths() -> List[Path]:
    roots: List[Path] = []
    for root in get_allowed_roots():
        try:
            roots.append(Path(root).expanduser().resolve())
        except OSError:
            roots.append(Path(root).expanduser())
    return roots


def resolved_allowed_roots() -> List[str]:
    return [str(root) for root in resolved_root_paths()]


def is_inside_allowed_roots(path: str | Path) -> bool:
    root_paths = resolved_root_paths()
    if not root_paths:
        return False
    try:
        resolved = Path(path).expanduser().resolve()
    except OSError:
        return False
    return any(resolved == root or resolved.is_relative_to(root) for root in root_paths)


def resolve_fenced_path(raw: str, label: str = "path", require_dir: bool = True) -> Path:
    """Resolve a user path and enforce the workspace `allowed_roots` fence.

    `.resolve()` follows symlinks, so a symlink inside an allowed root cannot be
    used to escape it.
    """
    if not raw or not str(raw).strip():
        raise ValueError(f"{label} is required")
    path = Path(str(raw).strip()).expanduser()
    if not path.is_absolute():
        raise ValueError(f"{label} must be an absolute path: {raw!r}")
    try:
        resolved = path.resolve()
    except OSError as exc:
        raise ValueError(f"invalid {label}: {exc}") from exc

    roots = resolved_root_paths()
    if not roots:
        raise ValueError(
            "allowed_roots is empty — open Settings → Allowed roots and add at least one folder."
        )
    if not any(resolved == root or resolved.is_relative_to(root) for root in roots):
        raise ValueError(f"{label} {resolved} is outside allowed_roots")
    if require_dir and not resolved.is_dir():
        raise ValueError(f"{label} is not a directory: {resolved}")
    return resolved
