"""Escalating, pairing-safe shrinking of an AnthropicRequest after a context error.

Context-length errors are raised by the upstream after the whole request has been
translated, so the proxy reacts by mutating the internal request (shared by every
provider and ingress) and translating again. Each level makes progress and never
leaves an orphan `tool_use`/`tool_result` pair behind.
"""

from typing import Any, List

from models.anthropic import AnthropicRequest
from proxy.image_context import drop_all_but_newest

MAX_SHRINK_LEVELS = 4
TOOL_RESULT_CHAR_CAP = 16000
TOOL_RESULT_CHAR_CAP_HARD = 4000
TEXT_CHAR_CAP = 12000


def _truncate_string(text: str, cap: int) -> str:
    if not isinstance(text, str) or len(text) <= cap:
        return text
    half = max(1, cap // 2)
    omitted = len(text) - half * 2
    return f"{text[:half]}\n…[{omitted} chars truncated to fit context window]…\n{text[-half:]}"


def _truncate_tool_result_content(content: Any, cap: int) -> tuple[Any, bool]:
    if isinstance(content, str):
        new = _truncate_string(content, cap)
        return new, new != content
    if not isinstance(content, list):
        return content, False
    text_parts = [
        part
        for part in content
        if isinstance(part, dict)
        and part.get("type") == "text"
        and isinstance(part.get("text"), str)
    ]
    total = sum(len(part["text"]) for part in text_parts)
    if not text_parts or total <= cap:
        return content, False
    per_part = max(500, cap // len(text_parts))
    changed = False
    new_content = []
    for part in content:
        if (
            isinstance(part, dict)
            and part.get("type") == "text"
            and isinstance(part.get("text"), str)
            and len(part["text"]) > per_part
        ):
            new_content.append({**part, "text": _truncate_string(part["text"], per_part)})
            changed = True
        else:
            new_content.append(part)
    return (new_content if changed else content), changed


def trim_large_tool_results(request: AnthropicRequest, cap: int = TOOL_RESULT_CHAR_CAP) -> bool:
    changed = False
    for message in request.messages or []:
        content = message.content
        if not isinstance(content, list):
            continue
        new_blocks = []
        message_changed = False
        for block in content:
            if isinstance(block, dict) and block.get("type") == "tool_result":
                new_nested, nested_changed = _truncate_tool_result_content(block.get("content"), cap)
                if nested_changed:
                    new_blocks.append({**block, "content": new_nested})
                    message_changed = True
                    continue
            new_blocks.append(block)
        if message_changed:
            message.content = new_blocks
            changed = True
    return changed


def trim_large_text(request: AnthropicRequest, cap: int = TEXT_CHAR_CAP) -> bool:
    changed = False
    for message in request.messages or []:
        content = message.content
        if isinstance(content, str):
            new = _truncate_string(content, cap)
            if new != content:
                message.content = new
                changed = True
            continue
        if not isinstance(content, list):
            continue
        new_blocks = []
        message_changed = False
        for block in content:
            if isinstance(block, dict) and block.get("type") in ("text", "thinking"):
                key = "text" if block.get("type") == "text" else "thinking"
                value = block.get(key)
                if isinstance(value, str) and len(value) > cap:
                    new_blocks.append({**block, key: _truncate_string(value, cap)})
                    message_changed = True
                    continue
            new_blocks.append(block)
        if message_changed:
            message.content = new_blocks
            changed = True
    return changed


def _content_is_tool_result_only(content: Any) -> bool:
    return (
        isinstance(content, list)
        and bool(content)
        and all(isinstance(block, dict) and block.get("type") == "tool_result" for block in content)
    )


def _turn_groups(messages) -> List[List[Any]]:
    groups: List[List[Any]] = []
    current: List[Any] = []
    for message in messages:
        starts_new = message.role == "user" and not _content_is_tool_result_only(message.content)
        if starts_new and current:
            groups.append(current)
            current = [message]
        else:
            current.append(message)
    if current:
        groups.append(current)
    return groups


def drop_oldest_turns(request: AnthropicRequest, keep_groups: int = 1) -> bool:
    groups = _turn_groups(list(request.messages or []))
    if len(groups) <= keep_groups:
        return False
    drop_count = min(max(1, len(groups) // 2), len(groups) - keep_groups)
    request.messages = [message for group in groups[drop_count:] for message in group]
    return True


def keep_last_turn_only(request: AnthropicRequest) -> bool:
    groups = _turn_groups(list(request.messages or []))
    if len(groups) <= 1:
        return False
    request.messages = list(groups[-1])
    return True


def shrink_request(request: AnthropicRequest, level: int) -> bool:
    """Apply one shrinking level. Returns True when the request changed."""
    if level <= 0:
        return drop_all_but_newest(request)
    if level == 1:
        return trim_large_tool_results(request)
    if level == 2:
        return drop_oldest_turns(request)
    if level == 3:
        changed = keep_last_turn_only(request)
        if trim_large_tool_results(request, TOOL_RESULT_CHAR_CAP_HARD):
            changed = True
        if trim_large_text(request, TEXT_CHAR_CAP):
            changed = True
        return changed
    return False
