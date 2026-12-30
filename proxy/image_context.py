"""Proxy-level image budget: drop the oldest images before they reach an upstream.

Long agent sessions keep every screenshot from earlier turns, so a request
eventually exceeds the provider's per-request image cap and is rejected with
HTTP 400 even though the user attached nothing new. Pruning happens once on the
internal `AnthropicRequest` (after ingress conversion, before
`translate_request`), which is the only seam shared by every provider adapter
and every ingress.

What is preserved:

* message structure — messages are never removed, an image block is replaced by
  a text placeholder (or dropped, when placeholders are off);
* tool-call/result pairing — pruning never touches `tool_use`/`tool_result`
  blocks themselves, only image blocks nested in their content;
* the newest images — `keep_recent` counts back from the end of the history;
* determinism — the same history always yields the same pruned prefix, so a
  prompt cache sees a stable prefix instead of a shifting one.
"""

from typing import Any, Dict, List, Optional, Tuple

from config import image_limits
from config.logging import log_info
from config.model_map import model_mapper
from models.anthropic import AnthropicRequest

PLACEHOLDER = "[image omitted: {count} earlier image(s) pruned to stay under the {limit}-image limit]"

_STATS: Dict[str, Any] = {"requests": 0, "total_pruned": 0, "last": {}}


def reset_stats() -> None:
    _STATS.update({"requests": 0, "total_pruned": 0, "last": {}})


def stats() -> Dict[str, Any]:
    """Snapshot for the Test lab and debugging: cumulative counters plus the last prune."""
    return {
        "requests": _STATS["requests"],
        "total_pruned": _STATS["total_pruned"],
        "last": dict(_STATS["last"]),
    }


def _record(report: Dict[str, Any]) -> None:
    _STATS["requests"] += 1
    _STATS["total_pruned"] += int(report.get("pruned") or 0)
    _STATS["last"] = dict(report)


def route_key_for(requested_model: str) -> str:
    """Route key a per-route override is stored under.

    Direct `<provider>/<model>` requests bypass ModelMapper, so the provider id
    is the route; routed models use the mapping key that matched (`claude`,
    `codex`, an exact model alias), falling back to the requested model itself.
    """
    direct = requested_model.split("/", 1)[0] if "/" in requested_model else ""
    if direct and direct in {"openrouter", "deepseekplatform", "googleaistudio", "commandcode"}:
        return direct
    try:
        from config.custom_providers import load_custom_providers

        if direct and direct in load_custom_providers():
            return direct
    except Exception:
        pass
    try:
        key, _ = model_mapper.match(requested_model)
    except ValueError:
        return requested_model
    return key or requested_model


def _image_locations(request: AnthropicRequest) -> List[Tuple[List[Dict[str, Any]], int]]:
    """Every image block in document order as (container list, index)."""
    locations: List[Tuple[List[Dict[str, Any]], int]] = []
    for message in request.messages or []:
        content = message.content
        if not isinstance(content, list):
            continue
        for index, block in enumerate(content):
            if not isinstance(block, dict):
                continue
            block_type = block.get("type")
            if block_type == "image":
                locations.append((content, index))
            elif block_type == "tool_result":
                nested = block.get("content")
                if not isinstance(nested, list):
                    continue
                for nested_index, part in enumerate(nested):
                    if isinstance(part, dict) and part.get("type") == "image":
                        locations.append((nested, nested_index))
    return locations


def count_images(request: AnthropicRequest) -> int:
    return len(_image_locations(request))


def _image_bytes(location: Tuple[List[Dict[str, Any]], int]) -> int:
    """Approximate UTF-8 size of one image block's payload (base64 or URL)."""
    container, index = location
    source = container[index].get("source") or {}
    data = source.get("data") or source.get("url") or ""
    return len(data) if isinstance(data, str) else 0


def _total_image_bytes(locations: List[Tuple[List[Dict[str, Any]], int]]) -> int:
    return sum(_image_bytes(location) for location in locations)


def _is_protected(location: Tuple[List[Dict[str, Any]], int]) -> bool:
    """An image the client marked `cache_control` is a deliberate reference."""
    container, index = location
    block = container[index]
    return bool(block.get("cache_control"))


def _placeholder(count: int, limit: int) -> Dict[str, Any]:
    return {"type": "text", "text": PLACEHOLDER.format(count=count, limit=limit)}


def _apply(drop: List[Tuple[List[Dict[str, Any]], int]], limit: int, placeholder: bool) -> None:
    """Replace or remove the dropped blocks, keeping every container non-empty."""
    dropping: Dict[int, List[int]] = {}
    by_id: Dict[int, List[Dict[str, Any]]] = {}
    for container, index in drop:
        dropping.setdefault(id(container), []).append(index)
        by_id[id(container)] = container

    for container_id, indexes in dropping.items():
        container = by_id[container_id]
        for index in sorted(indexes, reverse=True):
            if placeholder:
                container[index] = _placeholder(len(indexes), limit)
            else:
                del container[index]
        if not container:
            container.append(_placeholder(len(indexes), limit))


def drop_all_but_newest(request: AnthropicRequest, keep: int = 1) -> bool:
    """Context-recovery helper: replace every image except the newest `keep`."""
    locations = _image_locations(request)
    if len(locations) <= keep:
        return False
    drop = locations[: len(locations) - keep]
    _apply(drop, keep, True)
    return True


def prune(request: AnthropicRequest, limit_override: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """Prune old images in place. Returns a report (also recorded in `stats()`)."""
    route = route_key_for(request.model)
    limits = limit_override or image_limits.limits_for(route)
    total = count_images(request)
    max_bytes = int(limits.get("max_bytes") or 0)
    locations = _image_locations(request)
    bytes_before = _total_image_bytes(locations)
    report = {
        "model": request.model,
        "route": route,
        "before": total,
        "after": total,
        "pruned": 0,
        "limit": limits["max_images"],
        "max_bytes": max_bytes,
        "bytes_before": bytes_before,
        "bytes_after": bytes_before,
        "enabled": bool(limits["enable"]),
        "protected": 0,
    }
    if not limits["enable"] or total == 0:
        _record(report)
        return report

    limit = int(limits["max_images"])
    keep_recent = int(limits["keep_recent"])
    # Never destroy the newest images, even when that exceeds the cap: a request
    # that loses the image the model is currently reasoning about is worse than
    # one that may still be rejected.
    allowed = max(limit, keep_recent)
    report["protected"] = min(keep_recent, total)
    over_count = total > allowed
    over_bytes = max_bytes > 0 and bytes_before > max_bytes
    if not over_count and not over_bytes:
        _record(report)
        return report

    # Oldest first; explicitly protected images (client `cache_control`) go last
    # so they survive while anything unprotected can still pay for the cap.
    candidates = locations[: max(0, len(locations) - keep_recent)]
    candidates.sort(key=lambda location: 1 if _is_protected(location) else 0)
    drop: List[Tuple[List[Dict[str, Any]], int]] = []
    remaining = bytes_before
    for location in candidates:
        if len(drop) >= total - allowed and not (max_bytes > 0 and remaining > max_bytes):
            break
        drop.append(location)
        remaining -= _image_bytes(location)

    if not drop:
        _record(report)
        return report
    _apply(drop, allowed, bool(limits["placeholder"]))

    report["after"] = total - len(drop)
    report["pruned"] = len(drop)
    report["bytes_after"] = remaining
    log_info(
        f"[🖼️] Pruned {report['pruned']} of {total} image(s) "
        f"(route={report['route']}, limit={limit}, bytes_limit={max_bytes}, kept={report['after']})"
    )
    _record(report)
    return report
