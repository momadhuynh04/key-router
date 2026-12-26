"""Distinguish real agent turns from auxiliary model requests.

Claude Code issues extra side queries (for example its WebSearch side query)
and Codex issues compaction requests. Neither is the end of an agent turn, so
they must not trigger the turn-finish sound.
"""

from typing import Any

COMPACTION_MARKERS = (
    "Respond with TEXT ONLY. Do NOT call any tools",
    "create a detailed summary of the conversation so far",
    "You are performing a CONTEXT CHECKPOINT COMPACTION",
    "CONTEXT CHECKPOINT COMPACTION",
)

AUXILIARY_SYSTEM_MARKERS = (
    "You run a web search for another Claude model",
    "You are performing a CONTEXT CHECKPOINT COMPACTION",
    "You are a security monitor for autonomous AI coding agents",
    "Your job is to evaluate whether the agent's latest action should be blocked",
)

AUXILIARY_USER_MARKERS = (
    "Perform a web search for the query:",
)

SEARCH_TOOL_NAMES = {"web_search", "websearch", "web_search_xng"}
WEB_TOOL_NAMES = SEARCH_TOOL_NAMES | {"web_fetch", "webfetch"}


def _content_text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for block in content:
            if isinstance(block, dict):
                text = block.get("text")
                if isinstance(text, str):
                    parts.append(text)
            elif isinstance(block, str):
                parts.append(block)
        return "\n".join(parts)
    return ""


def system_text(request: Any) -> str:
    return _content_text(getattr(request, "system", None))


def last_user_text(request: Any) -> str:
    for message in reversed(getattr(request, "messages", None) or []):
        role = getattr(message, "role", None)
        if role is None and isinstance(message, dict):
            role = message.get("role")
        if role != "user":
            continue
        content = getattr(message, "content", None)
        if content is None and isinstance(message, dict):
            content = message.get("content")
        return _content_text(content)
    return ""


def is_compaction_request(request: Any) -> bool:
    text = last_user_text(request)
    return any(marker in text for marker in COMPACTION_MARKERS)


def is_auxiliary_request(request: Any) -> bool:
    system = system_text(request)
    if any(marker in system for marker in AUXILIARY_SYSTEM_MARKERS):
        return True
    last = last_user_text(request)
    if any(marker in last for marker in AUXILIARY_USER_MARKERS):
        return True
    return False


def has_agent_tools(request: Any) -> bool:
    """True when the client offered at least one non-web function tool.

    Agent turns (Claude Code, Codex) always declare their normal tools; side
    queries and title helpers declare none (or only hosted web search).
    """
    for tool in getattr(request, "tools", None) or []:
        if not isinstance(tool, dict):
            continue
        tool_type = str(tool.get("type") or "").lower()
        if tool_type.startswith(("web_search", "web_fetch")):
            continue
        name = str(tool.get("name") or "").strip().lower()
        if not name or name in WEB_TOOL_NAMES:
            continue
        return True
    return False


def should_notify(request: Any) -> bool:
    return (
        not is_compaction_request(request)
        and not is_auxiliary_request(request)
        and has_agent_tools(request)
    )
