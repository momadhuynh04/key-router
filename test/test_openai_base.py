import pytest
import json
from unittest.mock import patch, MagicMock
from provider.openai_base import (
    _anthropic_content_to_openai,
    _openai_tool_calls_to_anthropic,
    _repair_tool_call_pairing,
    _is_context_length_error,
    NO_TOOL_RESULT,
    OpenAIBaseProvider
)
from models.anthropic import AnthropicRequest, Message, Thinking

# ----------------------------------------
# 1. Test Content Conversion Methods
# ----------------------------------------

def test_anthropic_content_to_openai_text():
    content = [{"type": "text", "text": "Hello world"}]
    result = _anthropic_content_to_openai("user", content)
    assert result == [{"role": "user", "content": "Hello world"}]

def test_anthropic_content_to_openai_image():
    content = [
        {"type": "text", "text": "Describe this"},
        {"type": "image", "source": {"type": "base64", "media_type": "image/jpeg", "data": "abc123"}},
        {"type": "image", "source": {"type": "url", "url": "https://example.com/a.png"}},
    ]
    result = _anthropic_content_to_openai("user", content)
    assert result == [{
        "role": "user",
        "content": [
            {"type": "text", "text": "Describe this"},
            {"type": "image_url", "image_url": {"url": "data:image/jpeg;base64,abc123"}},
            {"type": "image_url", "image_url": {"url": "https://example.com/a.png"}},
        ],
    }]

def test_anthropic_content_to_openai_drops_thinking_only_assistant():
    result = _anthropic_content_to_openai(
        "assistant", [{"type": "thinking", "thinking": "internal reasoning"}]
    )
    assert result == []


def test_anthropic_content_to_openai_keeps_tool_use_with_thinking():
    result = _anthropic_content_to_openai("assistant", [
        {"type": "thinking", "thinking": "internal reasoning"},
        {"type": "tool_use", "id": "toolu_1", "name": "exec", "input": {"cmd": "ls"}},
    ])
    assert len(result) == 1
    assert result[0]["content"] == ""
    assert result[0]["tool_calls"][0]["function"]["name"] == "exec"


def test_anthropic_content_to_openai_tool_use():
    content = [{
        "type": "tool_use",
        "id": "toolu_abc123",
        "name": "get_weather",
        "input": {"location": "London"}
    }]
    result = _anthropic_content_to_openai("assistant", content)
    # The output should have stripped "toolu_" prefix
    assert len(result) == 1
    assert result[0]["role"] == "assistant"
    assert len(result[0]["tool_calls"]) == 1
    
    tc = result[0]["tool_calls"][0]
    assert tc["id"] == "abc123"
    assert tc["function"]["name"] == "get_weather"
    assert json.loads(tc["function"]["arguments"]) == {"location": "London"}

def test_anthropic_content_to_openai_tool_result():
    content = [{
        "type": "tool_result",
        "tool_use_id": "toolu_xyz789",
        "content": [{"type": "text", "text": "Sunny, 20C"}]
    }]
    result = _anthropic_content_to_openai("user", content)
    assert len(result) == 1
    assert result[0]["role"] == "tool"
    # The output should have stripped "toolu_" prefix
    assert result[0]["tool_call_id"] == "xyz789"
    assert result[0]["content"] == "Sunny, 20C"

def test_user_text_follows_tool_messages():
    """A user turn carrying text plus a tool_result must not sit between the
    assistant tool_calls message and its tool message (OpenAI rejects that)."""
    content = [
        {"type": "text", "text": "<system-reminder>interrupted</system-reminder>"},
        {"type": "tool_result", "tool_use_id": "toolu_xyz789", "content": "done"},
    ]
    result = _anthropic_content_to_openai("user", content)
    assert [m["role"] for m in result] == ["tool", "user"]
    assert result[0]["tool_call_id"] == "xyz789"
    assert result[1]["content"] == "<system-reminder>interrupted</system-reminder>"


def test_tool_result_images_are_kept_as_user_message():
    content = [{
        "type": "tool_result",
        "tool_use_id": "toolu_img",
        "content": [
            {"type": "text", "text": "Read image"},
            {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": "AAA"}},
        ],
    }]
    result = _anthropic_content_to_openai("user", content)
    assert [m["role"] for m in result] == ["tool", "user"]
    assert result[0]["content"] == "Read image"
    parts = result[1]["content"]
    assert parts[0] == {"type": "text", "text": "[images returned by tool call]"}
    assert parts[1] == {"type": "image_url", "image_url": {"url": "data:image/png;base64,AAA"}}


def test_repair_tool_call_pairing_adds_missing_result():
    messages = [
        {"role": "user", "content": "go"},
        {"role": "assistant", "content": "", "tool_calls": [{"id": "a", "type": "function", "function": {"name": "x", "arguments": "{}"}}]},
        {"role": "user", "content": "[Request interrupted by user for tool use]"},
    ]
    repaired = _repair_tool_call_pairing(messages)
    assert [m["role"] for m in repaired] == ["user", "assistant", "tool", "user"]
    assert repaired[2]["tool_call_id"] == "a"
    assert repaired[2]["content"] == NO_TOOL_RESULT


def test_repair_tool_call_pairing_drops_orphan_tool_message():
    messages = [
        {"role": "tool", "tool_call_id": "ghost", "content": "stale"},
        {"role": "user", "content": "hi"},
    ]
    assert _repair_tool_call_pairing(messages) == [{"role": "user", "content": "hi"}]


def test_repair_tool_call_pairing_merges_parallel_assistant_turns():
    """Claude Code emits one assistant turn per parallel Read; OpenAI rejects two in a row."""
    messages = [
        {"role": "user", "content": "read both"},
        {"role": "assistant", "content": "", "tool_calls": [
            {"id": "a", "type": "function", "function": {"name": "Read", "arguments": "{}"}},
        ]},
        {"role": "assistant", "content": "", "tool_calls": [
            {"id": "b", "type": "function", "function": {"name": "Read", "arguments": "{}"}},
        ]},
        {"role": "tool", "tool_call_id": "a", "content": "ok"},
        {"role": "tool", "tool_call_id": "b", "content": "ok"},
    ]
    repaired = _repair_tool_call_pairing(messages)

    assert [m["role"] for m in repaired] == ["user", "assistant", "tool", "tool"]
    assert [call["id"] for call in repaired[1]["tool_calls"]] == ["a", "b"]


def test_repair_tool_call_pairing_defers_user_images_until_after_tools():
    """A tool_result image becomes a follow-up user message; it must not split the tool block."""
    messages = [
        {"role": "assistant", "content": "", "tool_calls": [
            {"id": "a", "type": "function", "function": {"name": "Read", "arguments": "{}"}},
            {"id": "b", "type": "function", "function": {"name": "Read", "arguments": "{}"}},
        ]},
        {"role": "tool", "tool_call_id": "a", "content": ""},
        {"role": "user", "content": [{"type": "text", "text": "[images returned by tool call]"}]},
        {"role": "tool", "tool_call_id": "b", "content": ""},
        {"role": "user", "content": [{"type": "text", "text": "[images returned by tool call]"}]},
    ]
    repaired = _repair_tool_call_pairing(messages)

    assert [m["role"] for m in repaired] == ["assistant", "tool", "tool", "user", "user"]


def test_repair_tool_call_pairing_keeps_real_results_when_parallel():
    messages = [
        {"role": "assistant", "content": "", "tool_calls": [
            {"id": "a", "type": "function", "function": {"name": "Read", "arguments": "{}"}},
        ]},
        {"role": "assistant", "content": "", "tool_calls": [
            {"id": "b", "type": "function", "function": {"name": "Read", "arguments": "{}"}},
        ]},
        {"role": "tool", "tool_call_id": "a", "content": "file-a"},
        {"role": "tool", "tool_call_id": "b", "content": "file-b"},
    ]
    repaired = _repair_tool_call_pairing(messages)

    assert [m["content"] for m in repaired if m["role"] == "tool"] == ["file-a", "file-b"]


def test_repair_tool_call_pairing_fills_the_gap_before_user_text():
    messages = [
        {"role": "assistant", "content": "", "tool_calls": [
            {"id": "a", "type": "function", "function": {"name": "x", "arguments": "{}"}},
            {"id": "b", "type": "function", "function": {"name": "y", "arguments": "{}"}},
        ]},
        {"role": "tool", "tool_call_id": "a", "content": "ok"},
        {"role": "user", "content": "continue"},
    ]
    repaired = _repair_tool_call_pairing(messages)
    assert [m["role"] for m in repaired] == ["assistant", "tool", "tool", "user"]
    assert repaired[2]["tool_call_id"] == "b"


def test_openai_tool_calls_to_anthropic():
    tool_calls = [{
        "id": "call_def456",
        "function": {
            "name": "search",
            "arguments": '{"query": "OpenAI"}'
        }
    }]
    result = _openai_tool_calls_to_anthropic(tool_calls)
    assert len(result) == 1
    assert result[0]["type"] == "tool_use"
    # Ensure it prefixed with toolu_
    assert result[0]["id"] == "toolu_call_def456"
    assert result[0]["name"] == "search"
    assert result[0]["input"] == {"query": "OpenAI"}

def test_openai_tool_calls_to_anthropic_already_prefixed():
    tool_calls = [{
        "id": "toolu_1234",
        "function": {
            "name": "ping",
            "arguments": '{}'
        }
    }]
    result = _openai_tool_calls_to_anthropic(tool_calls)
    assert len(result) == 1
    # Ensure it didn't prefix twice
    assert result[0]["id"] == "toolu_1234"

# ----------------------------------------
# 2. Test Provider Translation
# ----------------------------------------

@pytest.mark.asyncio
async def test_translate_request_happy_path():
    provider = OpenAIBaseProvider(base_url="http://test", api_key="test", target_model="test-model")
    
    # Complex system prompt (array format)
    req = AnthropicRequest(
        model="claude-3-opus",
        messages=[Message(role="user", content="Hi")],
        system=[{"type": "text", "text": "You are helpful", "cache_control": {"type": "ephemeral"}}],
        temperature=0.5,
        max_tokens=1000,
        stop_sequences=["STOP"],
        tools=[{
            "name": "say_hello",
            "description": "Says hello",
            "input_schema": {"type": "object", "properties": {}}
        }]
    )
    
    body = await provider.translate_request(req)
    
    assert body["model"] == "test-model"
    assert body["temperature"] == 0.5
    assert body["max_tokens"] == 1000
    
    # System message translation
    assert len(body["messages"]) == 2
    assert body["messages"][0]["role"] == "system"
    assert body["messages"][0]["content"] == "You are helpful"
    assert body["messages"][1]["role"] == "user"
    assert body["messages"][1]["content"] == "Hi"
    
    # Tool translation
    assert len(body["tools"]) == 1
    assert body["tools"][0]["function"]["name"] == "say_hello"

# ----------------------------------------
# 3. Test Generate (Non-Streaming)
# ----------------------------------------

@pytest.mark.asyncio
@patch('httpx.AsyncClient.post')
async def test_generate_happy_path(mock_post):
    # Mock normal response
    mock_response = MagicMock()
    mock_response.raise_for_status.return_value = None
    mock_response.json.return_value = {
        "id": "chatcmpl-123",
        "choices": [{
            "message": {
                "role": "assistant",
                "content": "I am here"
            },
            "finish_reason": "stop"
        }],
        "usage": {
            "prompt_tokens": 10,
            "completion_tokens": 5
        }
    }
    mock_post.return_value = mock_response

    provider = OpenAIBaseProvider(base_url="http://test", api_key="test", target_model="test")
    resp = await provider.generate({"messages": []})
    
    assert resp.type == "message"
    assert resp.role == "assistant"
    assert resp.stop_reason == "end_turn"
    assert len(resp.content) == 1
    assert resp.content[0]["type"] == "text"
    assert resp.content[0]["text"] == "I am here"
    assert resp.usage.input_tokens == 10
    assert resp.usage.output_tokens == 5

@pytest.mark.asyncio
@patch('httpx.AsyncClient.post')
async def test_generate_tool_call(mock_post):
    # Mock response with tool calls
    mock_response = MagicMock()
    mock_response.raise_for_status.return_value = None
    mock_response.json.return_value = {
        "choices": [{
            "message": {
                "role": "assistant",
                "content": None,
                "tool_calls": [{
                    "id": "call_mocked",
                    "function": {"name": "test_tool", "arguments": '{"k":"v"}'}
                }]
            },
            "finish_reason": "tool_calls"
        }],
        "usage": {}
    }
    mock_post.return_value = mock_response

    provider = OpenAIBaseProvider(base_url="http://test", api_key="test", target_model="test")
    resp = await provider.generate({"messages": []})
    
    assert resp.stop_reason == "tool_use"
    assert len(resp.content) == 1
    assert resp.content[0]["type"] == "tool_use"
    assert resp.content[0]["id"] == "toolu_call_mocked"
    assert resp.content[0]["name"] == "test_tool"
    assert resp.content[0]["input"] == {"k": "v"}

@pytest.mark.asyncio
@patch('httpx.AsyncClient.post')
async def test_generate_api_error(mock_post):
    import httpx
    # Mock HTTP error
    mock_response = MagicMock()
    mock_response.status_code = 400
    mock_response.text = '{"error": "bad request"}'
    
    error = httpx.HTTPStatusError("Bad Request", request=MagicMock(), response=mock_response)
    mock_response.raise_for_status.side_effect = error
    mock_post.return_value = mock_response

    provider = OpenAIBaseProvider(base_url="http://test", api_key="test", target_model="test")
    
    with pytest.raises(httpx.HTTPStatusError):
        await provider.generate({"messages": []})

# ----------------------------------------
# 9. Reasoning Effort Mapping (thinking → reasoning_effort)
# ----------------------------------------

@pytest.mark.asyncio
async def test_thinking_to_reasoning_effort_xhigh():
    """budget_tokens > 16000 → xhigh"""
    provider = OpenAIBaseProvider(base_url="http://test", api_key="test", target_model="test")
    req = AnthropicRequest(
        model="claude-sonnet-4-5",
        messages=[Message(role="user", content="test")],
        thinking=Thinking(type="enabled", budget_tokens=20000)
    )
    body = await provider.translate_request(req)
    assert "reasoning_effort" in body
    assert body["reasoning_effort"] == "xhigh"


@pytest.mark.asyncio
async def test_thinking_to_reasoning_effort_high():
    """budget_tokens 8001–16000 → high"""
    provider = OpenAIBaseProvider(base_url="http://test", api_key="test", target_model="test")
    req = AnthropicRequest(
        model="claude-sonnet-4-5",
        messages=[Message(role="user", content="test")],
        thinking=Thinking(type="enabled", budget_tokens=10000)
    )
    body = await provider.translate_request(req)
    assert body["reasoning_effort"] == "high"


@pytest.mark.asyncio
async def test_thinking_to_reasoning_effort_medium():
    """budget_tokens 2001–8000 → medium"""
    provider = OpenAIBaseProvider(base_url="http://test", api_key="test", target_model="test")
    req = AnthropicRequest(
        model="claude-sonnet-4-5",
        messages=[Message(role="user", content="test")],
        thinking=Thinking(type="enabled", budget_tokens=4000)
    )
    body = await provider.translate_request(req)
    assert body["reasoning_effort"] == "medium"


@pytest.mark.asyncio
async def test_thinking_to_reasoning_effort_low():
    """budget_tokens ≤ 2000 → low"""
    provider = OpenAIBaseProvider(base_url="http://test", api_key="test", target_model="test")
    req = AnthropicRequest(
        model="claude-sonnet-4-5",
        messages=[Message(role="user", content="test")],
        thinking=Thinking(type="enabled", budget_tokens=1000)
    )
    body = await provider.translate_request(req)
    assert body["reasoning_effort"] == "low"


@pytest.mark.asyncio
async def test_no_thinking_no_reasoning_effort():
    """Without thinking, reasoning_effort should NOT be in body."""
    provider = OpenAIBaseProvider(base_url="http://test", api_key="test", target_model="test")
    req = AnthropicRequest(
        model="claude-sonnet-4-5",
        messages=[Message(role="user", content="test")]
    )
    body = await provider.translate_request(req)
    assert "reasoning_effort" not in body


@pytest.mark.asyncio
async def test_thinking_disabled_no_reasoning_effort():
    """thinking type='disabled' should NOT add reasoning_effort."""
    provider = OpenAIBaseProvider(base_url="http://test", api_key="test", target_model="test")
    req = AnthropicRequest(
        model="claude-sonnet-4-5",
        messages=[Message(role="user", content="test")],
        thinking=Thinking(type="disabled", budget_tokens=4000)
    )
    body = await provider.translate_request(req)
    assert "reasoning_effort" not in body


# ----------------------------------------
# 10. AnthropicRequest with thinking field
# ----------------------------------------

def test_anthropic_request_with_thinking():
    """AnthropicRequest correctly parses thinking field."""
    payload = {
        "model": "claude-sonnet-4-5",
        "messages": [{"role": "user", "content": "hello"}],
        "thinking": {"type": "enabled", "budget_tokens": 4000}
    }
    req = AnthropicRequest(**payload)
    assert req.thinking is not None
    assert req.thinking.type == "enabled"
    assert req.thinking.budget_tokens == 4000



@pytest.mark.asyncio
async def test_deepseek_body_never_sends_extra_body():
    provider = OpenAIBaseProvider(
        base_url="http://test", api_key="test", target_model="nvidia-nim/deepseek-ai/deepseek-v4.1-flash"
    )
    request = AnthropicRequest(model="claude", messages=[Message(role="user", content="hi")], max_tokens=16)

    body = await provider.translate_request(request)

    assert "extra_body" not in body
    assert body["thinking"] == {"type": "disabled"}


@pytest.mark.asyncio
async def test_nemotron_body_never_sends_extra_body():
    provider = OpenAIBaseProvider(
        base_url="http://test", api_key="test", target_model="nvidia/nemotron-3-ultra-550b-a55b"
    )
    request = AnthropicRequest(model="claude", messages=[Message(role="user", content="hi")], max_tokens=16)

    body = await provider.translate_request(request)

    assert "extra_body" not in body
    assert body["enable_thinking"] is False
    assert body["chat_template_kwargs"] == {"enable_thinking": False}


@pytest.mark.asyncio
async def test_anthropic_native_body_drops_extra_body():
    from provider.openrouter.adapter import OpenRouterAnthropicProvider

    provider = OpenRouterAnthropicProvider(target_model="dots/whatever")
    request = AnthropicRequest.model_validate({
        "model": "claude",
        "max_tokens": 16,
        "messages": [{"role": "user", "content": "hi"}],
        "extra_body": {"foo": "bar"},
    })

    body = await provider.translate_request(request)

    assert "extra_body" not in body


# ----------------------------------------
# Context-length recovery
# ----------------------------------------

def test_is_context_length_error():
    assert _is_context_length_error('{"code": "context_length_exceeded"}')
    assert _is_context_length_error("This request exceeds the model's maximum context length")
    assert _is_context_length_error("prompt is too long: 300000 tokens > 200000 maximum")
    assert _is_context_length_error("input token count exceeds the maximum number of tokens")
    assert not _is_context_length_error("insufficient tool messages")


def test_drop_all_but_newest_keeps_the_newest():
    from proxy.image_context import drop_all_but_newest
    request = AnthropicRequest(model="m", messages=[
        Message(role="user", content=[
            {"type": "text", "text": "old"},
            {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": "old"}},
        ]),
        Message(role="user", content=[
            {"type": "text", "text": "new"},
            {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": "new"}},
        ]),
    ])

    assert drop_all_but_newest(request) is True
    assert request.messages[0].content[1]["type"] == "text"
    assert request.messages[1].content[1]["type"] == "image"


def test_drop_oldest_turns_keeps_last_turn():
    from proxy.context_shrink import drop_oldest_turns
    request = AnthropicRequest(model="m", messages=[
        Message(role="user", content="a"),
        Message(role="assistant", content="b"),
        Message(role="user", content="c"),
        Message(role="assistant", content="d"),
        Message(role="user", content="e"),
    ])

    assert drop_oldest_turns(request) is True
    assert request.messages[-1].content == "e"
    assert request.messages[0].role == "user"


@pytest.mark.asyncio
async def test_translate_request_requests_stream_usage():
    provider = OpenAIBaseProvider(base_url="http://test", api_key="test", target_model="test")
    request = AnthropicRequest(
        model="test",
        messages=[Message(role="user", content="hi")],
        stream=True,
    )
    body = await provider.translate_request(request)
    assert body["stream_options"] == {"include_usage": True}


@pytest.mark.asyncio
async def test_stream_reports_usage_from_upstream():
    """Streaming usage must not be 0: Codex tracks context fill from it."""
    provider = OpenAIBaseProvider(base_url="http://test", api_key="test", target_model="test")

    class FakeResponse:
        status_code = 200
        async def __aenter__(self):
            return self
        async def __aexit__(self, *args):
            return False
        async def aiter_lines(self):
            yield 'data: {"choices":[{"delta":{"content":"ok"},"finish_reason":null}]}'
            yield 'data: {"choices":[{"delta":{},"finish_reason":"stop"}]}'
            yield 'data: {"choices":[],"usage":{"prompt_tokens":42,"completion_tokens":7,"prompt_tokens_details":{"cached_tokens":5},"completion_tokens_details":{"reasoning_tokens":3}}}'
            yield 'data: [DONE]'

    class FakeClient:
        def __init__(self, *args, **kwargs):
            pass
        async def __aenter__(self):
            return self
        async def __aexit__(self, *args):
            return False
        def stream(self, *args, **kwargs):
            return FakeResponse()

    with patch('provider.openai_base.httpx.AsyncClient', FakeClient):
        events = [ev async for ev in provider.stream({
            "model": "test",
            "messages": [{"role": "user", "content": "hi"}],
            "stream": True,
        })]

    start = events[0].data
    assert start["type"] == "message_start"
    assert start["message"]["usage"]["input_tokens"] > 0
    delta = next(ev.data for ev in events if ev.data["type"] == "message_delta")
    assert delta["usage"]["input_tokens"] == 42
    assert delta["usage"]["output_tokens"] == 7
    assert delta["usage"]["cache_read_input_tokens"] == 5
    assert delta["usage"]["reasoning_tokens"] == 3


@pytest.mark.asyncio
async def test_translate_request_honors_responses_parameters():
    provider = OpenAIBaseProvider(base_url="http://test", api_key="test", target_model="gpt-test")
    request = AnthropicRequest.model_validate({
        "model": "gpt-5-codex",
        "messages": [{"role": "user", "content": "hi"}],
        "tools": [{"name": "t", "description": "", "input_schema": {"type": "object", "properties": {}}}],
        "parallel_tool_calls": False,
        "reasoning_effort": "high",
        "response_format": {"type": "json_object"},
    })
    body = await provider.translate_request(request)

    assert body["parallel_tool_calls"] is False
    assert body["reasoning_effort"] == "high"
    assert body["response_format"] == {"type": "json_object"}


def test_anthropic_wire_body_strips_internal_fields_and_defaults_max_tokens():
    from provider.base import DEFAULT_ANTHROPIC_MAX_TOKENS, anthropic_wire_body

    request = AnthropicRequest.model_validate({
        "model": "m",
        "messages": [{"role": "user", "content": "hi"}],
        "reasoning_effort": "high",
        "parallel_tool_calls": False,
        "response_format": {"type": "json_object"},
        "tool_meta": {"t": {"custom": True}},
        "web_search": True,
    })
    body = anthropic_wire_body(request)

    assert body["max_tokens"] == DEFAULT_ANTHROPIC_MAX_TOKENS
    for field in ("reasoning_effort", "parallel_tool_calls", "response_format", "tool_meta", "web_search"):
        assert field not in body
