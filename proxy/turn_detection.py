"""Distinguish real main-agent turns from auxiliary and subagent requests.

Claude Code and Codex issue extra side queries (WebSearch side queries,
auto-mode/guardian classifiers, post-turn memory extraction, rollout
consolidation, title generation, compactions) as well as spawned subagents.
None of those mark the end of the user's main agent turn, so they must not
trigger the turn-finish sound.
"""

from typing import Any, Mapping, Optional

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
    "You are now acting as the memory extraction subagent",
    "Background memory extraction",
    "Analyze this rollout and produce JSON with `rollout_summary` and `rollout_slug`",
    "Generate a concise, single-line task title",
)

AUXILIARY_USER_MARKERS = (
    "Perform a web search for the query:",
    "Analyze this rollout and produce JSON with `rollout_summary` and `rollout_slug`",
    "Generate a concise, single-line task title",
)

SUBAGENT_MESSAGE_MARKERS = (
    "Your final report is delivered through SubagentHandback",
)

SUBAGENT_TOOL_NAMES = {
    "subagenthandback",
}

COMPACTION_HEADERS = (
    "x-claude-code-compaction",
    "x-cc-compaction-request",
)

AUXILIARY_HEADERS = (
    "x-claude-code-auxiliary-type",
    "x-claude-runner-nested-call",
    "x-codex-guardian",
    "x-openai-memgen-request",
)

SUBAGENT_HEADERS = (
    "x-claude-code-parent-agent-id",
    "x-openai-subagent",
    "x-codex-parent-thread-id",
)

WEB_TOOL_NAMES = {
    "web_search", "websearch", "web_search_xng", "web_fetch", "webfetch",
}


def _header_truthy(headers: Optional[Mapping[str, Any]], names: tuple[str, ...]) -> bool:
    if not headers:
        return False
    lowered = {str(k).lower(): str(v).strip() for k, v in headers.items() if v is not None}
    for name in names:
        val = lowered.get(name)
        if val and val.lower() not in ("0", "false", "no", "none"):
            return True
    return False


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


def _any_message_contains(request: Any, markers: tuple[str, ...]) -> bool:
    for message in getattr(request, "messages", None) or []:
        content = getattr(message, "content", None)
        if content is None and isinstance(message, dict):
            content = message.get("content")
        text = _content_text(content)
        if text and any(marker in text for marker in markers):
            return True
    return False


def is_compaction_request(
    request: Any,
    headers: Optional[Mapping[str, Any]] = None,
) -> bool:
    if _header_truthy(headers, COMPACTION_HEADERS):
        return True
    text = last_user_text(request)
    if any(marker in text for marker in COMPACTION_MARKERS):
        return True
    system = system_text(request)
    return any(marker in system for marker in COMPACTION_MARKERS)


def is_auxiliary_request(
    request: Any,
    headers: Optional[Mapping[str, Any]] = None,
) -> bool:
    if _header_truthy(headers, AUXILIARY_HEADERS):
        return True
    system = system_text(request)
    if any(marker in system for marker in AUXILIARY_SYSTEM_MARKERS):
        return True
    last = last_user_text(request)
    if any(marker in last for marker in AUXILIARY_USER_MARKERS):
        return True
    return False


def is_subagent_request(
    request: Any,
    headers: Optional[Mapping[str, Any]] = None,
) -> bool:
    if _header_truthy(headers, SUBAGENT_HEADERS):
        return True
    for tool in getattr(request, "tools", None) or []:
        if not isinstance(tool, dict):
            continue
        name = str(tool.get("name") or "").strip().lower()
        if name in SUBAGENT_TOOL_NAMES:
            return True
    system = system_text(request)
    if any(marker in system for marker in SUBAGENT_MESSAGE_MARKERS):
        return True
    if _any_message_contains(request, SUBAGENT_MESSAGE_MARKERS):
        return True
    return False


def _is_tool_choice_none(request: Any) -> bool:
    tc = getattr(request, "tool_choice", None)
    if isinstance(tc, str):
        return tc.strip().lower() == "none"
    if isinstance(tc, dict):
        return str(tc.get("type") or "").strip().lower() == "none"
    return False


def _is_structured_json_output(request: Any) -> bool:
    rf = getattr(request, "response_format", None)
    if isinstance(rf, dict):
        rf_type = str(rf.get("type") or "").strip().lower()
        if rf_type in ("json_schema", "json_object"):
            return True
    oc = getattr(request, "output_config", None)
    if isinstance(oc, dict) and isinstance(oc.get("format"), dict):
        fmt_type = str(oc["format"].get("type") or "").strip().lower()
        if fmt_type in ("json_schema", "json_object") or "schema" in oc["format"]:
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
        if not name or name in WEB_TOOL_NAMES or name in SUBAGENT_TOOL_NAMES:
            continue
        return True
    return False


def should_notify(
    request: Any,
    headers: Optional[Mapping[str, Any]] = None,
) -> bool:
    return (
        not is_compaction_request(request, headers=headers)
        and not is_auxiliary_request(request, headers=headers)
        and not is_subagent_request(request, headers=headers)
        and not _is_tool_choice_none(request)
        and not _is_structured_json_output(request)
        and has_agent_tools(request)
    )
