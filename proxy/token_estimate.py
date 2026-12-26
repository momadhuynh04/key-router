"""Cheap, dependency-free token estimates.

Clients such as Codex and Claude Code decide when to compact a conversation from
the `usage` reported on each turn. Some OpenAI-compatible upstreams do not return
usage while streaming, and a reported `input_tokens` of 0 makes clients believe the
context is empty — so they never auto-compact until the upstream rejects the request
with `context_length_exceeded`. These helpers give a sane order-of-magnitude number
instead of 0; they are never used to replace real upstream usage.
"""

import json
from typing import Any, Dict

from models.anthropic import AnthropicRequest

IMAGE_TOKENS = 1000


def _text_tokens(text: str) -> int:
    if not text:
        return 0
    ascii_chars = sum(1 for ch in text if ord(ch) < 128)
    other = len(text) - ascii_chars
    return max(1, ascii_chars // 4 + other)


def _content_tokens(content: Any) -> int:
    if content is None:
        return 0
    if isinstance(content, str):
        return _text_tokens(content)
    if isinstance(content, dict):
        block_type = content.get("type")
        if block_type in ("text", "input_text", "output_text", "thinking", "reasoning", "summary_text"):
            return _text_tokens(content.get("text") or content.get("thinking") or "")
        if block_type in ("image", "image_url", "input_image"):
            return IMAGE_TOKENS
        if block_type == "tool_use":
            return _text_tokens(content.get("name", "")) + _text_tokens(
                json.dumps(content.get("input") or {}, ensure_ascii=False)
            )
        if block_type == "tool_result":
            return _content_tokens(content.get("content"))
        return _text_tokens(json.dumps(content, ensure_ascii=False))
    if isinstance(content, list):
        return sum(_content_tokens(part) for part in content)
    return _text_tokens(str(content))


def estimate_gemini_tokens(body: Dict[str, Any]) -> int:
    """Approximate the prompt size of a Gemini generateContent request body."""
    total = 8
    system = body.get("systemInstruction") or body.get("system_instruction")
    if isinstance(system, dict):
        total += _content_tokens(system.get("parts") or [])
    for content in body.get("contents") or []:
        if not isinstance(content, dict):
            continue
        total += 4
        for part in content.get("parts") or []:
            if not isinstance(part, dict):
                continue
            if "text" in part:
                total += _text_tokens(str(part.get("text") or ""))
            elif any(key in part for key in ("inlineData", "inline_data", "fileData", "file_data")):
                total += IMAGE_TOKENS
            elif "functionResponse" in part or "function_response" in part:
                response = part.get("functionResponse") or part.get("function_response") or {}
                total += _text_tokens(str(response.get("name") or ""))
                total += _content_tokens(response.get("response", ""))
            elif "functionCall" in part or "function_call" in part:
                total += _text_tokens(json.dumps(part, ensure_ascii=False))
            else:
                total += _text_tokens(json.dumps(part, ensure_ascii=False))
    for tool in body.get("tools") or []:
        total += _text_tokens(json.dumps(tool, ensure_ascii=False))
    return max(1, total)


def estimate_openai_tokens(body: Dict[str, Any]) -> int:
    """Approximate the prompt size of an OpenAI Chat Completions request body."""
    total = 0
    for message in body.get("messages", []) or []:
        if not isinstance(message, dict):
            continue
        total += 4
        total += _content_tokens(message.get("content"))
        for tool_call in message.get("tool_calls") or []:
            if not isinstance(tool_call, dict):
                continue
            function = tool_call.get("function") or {}
            total += _text_tokens(function.get("name", ""))
            total += _text_tokens(function.get("arguments", ""))
    for tool in body.get("tools") or []:
        total += _text_tokens(json.dumps(tool, ensure_ascii=False))
    return max(1, total)


def estimate_anthropic_tokens(request: AnthropicRequest) -> int:
    """Approximate the prompt size of the internal Anthropic request model."""
    total = 8
    total += _content_tokens(request.system)
    for message in request.messages or []:
        total += 4
        total += _content_tokens(message.content)
    for tool in request.tools or []:
        total += _text_tokens(json.dumps(tool, ensure_ascii=False))
    return max(1, total)
