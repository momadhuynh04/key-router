"""Comprehensive regression tests for Claude Code (2.1.355-358) & Codex (0.179-0.180)
proxy protocol hardening across all ingress routers and provider adapters.
"""

import datetime
import json
import tomllib
from unittest.mock import MagicMock, patch

import httpx
import pytest
from fastapi.testclient import TestClient

import proxy.server
from config import codex_config
from config.codex_models import build_model_catalog
from models.anthropic import AnthropicRequest, AnthropicResponse, AnthropicUsage, Message, Thinking
from models.events import SSEEvent
from models.openai_compat import OpenAIRequest, ResponsesRequest
from provider.base import (
    anthropic_wire_body,
    iter_anthropic_sse_lines,
    parse_anthropic_response,
)
from provider.googleaistudio.adapter import GoogleAIStudioProvider, _sanitize_schema_for_gemini
from provider.openai_base import (
    OpenAIBaseProvider,
    _ThinkTagSplitter,
    _anthropic_tools_to_openai,
    _openai_tool_calls_to_anthropic,
)
from provider.openrouter.adapter import OpenRouterAnthropicProvider
from proxy import context_shrink, image_context, turn_detection
from proxy.errors import is_context_length_error, parse_error_payload
from proxy.openai_ingress import (
    anthropic_events_to_openai_stream,
    anthropic_response_to_openai_chat,
    openai_chat_to_anthropic,
)
from proxy.responses_ingress import (
    _extract_text_tool_calls,
    _is_garbled,
    _resolve_tool_alias,
    anthropic_events_to_responses_stream,
    looks_like_action_narration,
    responses_to_anthropic,
)

client = TestClient(proxy.server.app)


def _http_err(status: int, body: str) -> httpx.HTTPStatusError:
    req = httpx.Request("POST", "https://upstream.example/v1/test")
    resp = httpx.Response(status, text=body, request=req)
    return httpx.HTTPStatusError(f"HTTP {status}", request=req, response=resp)


# ---------------------------------------------------------------------------
# 1. Codex 0.180 catalog & TOML config safety
# ---------------------------------------------------------------------------

def test_codex_catalog_disables_code_mode_and_websockets(tmp_path):
    cache = tmp_path / "models_cache.json"
    cache.write_text(json.dumps({
        "models": [{
            "slug": "gpt-6-luna",
            "visibility": "list",
            "priority": 0,
            "shell_type": "unified_exec",
            "apply_patch_tool_type": "freeform",
            "tool_mode": "code_mode_only",
            "use_responses_lite": True,
            "prefer_websockets": True,
            "supports_search_tool": True,
            "model_messages": {"instructions_template": "You are Codex."},
        }]
    }), encoding="utf-8")

    catalog = build_model_catalog(
        exposed_models=["commandcode/deepseek/deepseek-v4.1-flash"],
        cache_path=str(cache),
    )
    entry = catalog["models"][0]
    assert entry["tool_mode"] is None
    assert entry["use_responses_lite"] is False
    assert entry["prefer_websockets"] is False
    assert entry["supports_search_tool"] is False
    assert entry["apply_patch_tool_type"] == "freeform"


def test_codex_toml_preserves_array_of_tables_and_dates():
    data = {
        "updated": datetime.date(2026, 12, 31),
        "inline_list": [{"a": 1}, {"b": "x"}],
        "nested": {"items": [1, 2, 3]},
    }
    dumped = codex_config._dump_toml(data)
    parsed = tomllib.loads(dumped)
    assert parsed["updated"] == datetime.date(2026, 12, 31)
    assert parsed["inline_list"] == [{"a": 1}, {"b": "x"}]
    assert parsed["nested"]["items"] == [1, 2, 3]


def test_codex_config_refuses_to_wipe_corrupt_toml(tmp_path):
    path = tmp_path / "config.toml"
    broken = "not = [valid toml\n"
    path.write_text(broken, encoding="utf-8")
    with pytest.raises(ValueError, match="Refusing to overwrite"):
        codex_config.setup_codex_config(config_path=str(path))
    assert path.read_text(encoding="utf-8") == broken


def test_codex_uninstall_removes_deselected_key_router_slug(tmp_path, monkeypatch):
    path = tmp_path / "config.toml"
    monkeypatch.setattr(
        codex_config,
        "_current_client_config",
        lambda: {"default_model": "", "selected": []},
    )
    path.write_text(
        'model = "commandcode/deepseek/deepseek-v4.1-flash"\n'
        'model_provider = "key-router"\n\n'
        '[model_providers.key-router]\n'
        'name = "key-router"\n',
        encoding="utf-8",
    )
    assert codex_config.uninstall_codex_config(str(path)) is True
    data = tomllib.loads(path.read_text(encoding="utf-8"))
    assert "model" not in data
    assert "model_provider" not in data


# ---------------------------------------------------------------------------
# 2. Parallel / interleaved streaming tool calls (OpenAI -> Responses & Chat)
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_openai_stream_parallel_interleaved_tool_calls_to_responses():
    """OpenAIBaseProvider opens multiple parallel tool blocks before emitting stops;
    Responses SSE translator must preserve every call and route interleaved deltas
    by Anthropic block index without overwriting tool #1.
    """
    events = [
        SSEEvent(event="message_start", data={"type": "message_start", "message": {"usage": {"input_tokens": 10}}}),
        SSEEvent(event="content_block_start", data={
            "type": "content_block_start", "index": 0,
            "content_block": {"type": "tool_use", "id": "toolu_c1", "name": "exec_command", "input": {}},
        }),
        SSEEvent(event="content_block_start", data={
            "type": "content_block_start", "index": 1,
            "content_block": {"type": "tool_use", "id": "toolu_c2", "name": "view_image", "input": {}},
        }),
        SSEEvent(event="content_block_delta", data={
            "type": "content_block_delta", "index": 0,
            "delta": {"type": "input_json_delta", "partial_json": '{"cmd":'},
        }),
        SSEEvent(event="content_block_delta", data={
            "type": "content_block_delta", "index": 1,
            "delta": {"type": "input_json_delta", "partial_json": '{"path":"a.png"}'},
        }),
        SSEEvent(event="content_block_delta", data={
            "type": "content_block_delta", "index": 0,
            "delta": {"type": "input_json_delta", "partial_json": '"ls"}'},
        }),
        SSEEvent(event="content_block_stop", data={"type": "content_block_stop", "index": 0}),
        SSEEvent(event="content_block_stop", data={"type": "content_block_stop", "index": 1}),
        SSEEvent(event="message_delta", data={
            "type": "message_delta", "delta": {"stop_reason": "tool_use"}, "usage": {"output_tokens": 12},
        }),
        SSEEvent(event="message_stop", data={"type": "message_stop"}),
    ]

    async def _gen():
        for e in events:
            yield e

    parsed = []
    async for raw in anthropic_events_to_responses_stream(_gen(), "test-model"):
        name = None
        for line in raw.splitlines():
            if line.startswith("event: "):
                name = line[7:]
            elif line.startswith("data: "):
                parsed.append((name, json.loads(line[6:])))

    names = [n for n, _ in parsed]
    assert names[0] == "response.created"
    assert names[1] == "response.in_progress"
    completed = dict(parsed)["response.completed"]
    out = completed["response"]["output"]
    assert len(out) == 2
    assert out[0]["name"] == "exec_command"
    assert json.loads(out[0]["arguments"]) == {"cmd": "ls"}
    assert out[1]["name"] == "view_image"
    assert json.loads(out[1]["arguments"]) == {"path": "a.png"}


@pytest.mark.asyncio
async def test_openai_stream_parallel_interleaved_tool_calls_to_chat():
    events = [
        SSEEvent(event="content_block_start", data={
            "type": "content_block_start", "index": 0,
            "content_block": {"type": "tool_use", "id": "toolu_a", "name": "f1", "input": {}},
        }),
        SSEEvent(event="content_block_start", data={
            "type": "content_block_start", "index": 1,
            "content_block": {"type": "tool_use", "id": "toolu_b", "name": "f2", "input": {}},
        }),
        SSEEvent(event="content_block_delta", data={
            "type": "content_block_delta", "index": 0,
            "delta": {"type": "input_json_delta", "partial_json": '{"x":1}'},
        }),
        SSEEvent(event="content_block_delta", data={
            "type": "content_block_delta", "index": 1,
            "delta": {"type": "input_json_delta", "partial_json": '{"y":2}'},
        }),
        SSEEvent(event="message_delta", data={
            "type": "message_delta", "delta": {"stop_reason": "max_tokens"}, "usage": {"output_tokens": 5},
        }),
        SSEEvent(event="message_stop", data={"type": "message_stop"}),
    ]

    async def _gen():
        for e in events:
            yield e

    chunks = []
    async for raw in anthropic_events_to_openai_stream(_gen(), "m"):
        if raw.startswith("data: ") and raw.strip() != "data: [DONE]":
            chunks.append(json.loads(raw[6:]))

    arg_chunks = [
        c["choices"][0]["delta"]["tool_calls"][0]
        for c in chunks
        if c["choices"][0]["delta"].get("tool_calls")
        and c["choices"][0]["delta"]["tool_calls"][0]["function"].get("arguments")
    ]
    assert arg_chunks == [
        {"index": 0, "function": {"arguments": '{"x":1}'}},
        {"index": 1, "function": {"arguments": '{"y":2}'}},
    ]
    assert chunks[-1]["choices"][0]["finish_reason"] == "length"


@pytest.mark.asyncio
async def test_responses_stream_custom_tool_emits_input_done_and_salvages_raw_patch():
    events = [
        SSEEvent(event="content_block_start", data={
            "type": "content_block_start", "index": 0,
            "content_block": {"type": "tool_use", "id": "toolu_p1", "name": "apply_patch", "input": {}},
        }),
        # Simulate unescaped newline inside JSON wrapper from a weak model
        SSEEvent(event="content_block_delta", data={
            "type": "content_block_delta", "index": 0,
            "delta": {"type": "input_json_delta", "partial_json": '{"input": "*** Begin Patch\n*** End Patch"}'},
        }),
        SSEEvent(event="content_block_stop", data={"type": "content_block_stop", "index": 0}),
        SSEEvent(event="message_delta", data={
            "type": "message_delta", "delta": {"stop_reason": "tool_use"}, "usage": {"output_tokens": 3},
        }),
        SSEEvent(event="message_stop", data={"type": "message_stop"}),
    ]

    async def _gen():
        for e in events:
            yield e

    parsed = []
    async for raw in anthropic_events_to_responses_stream(
        _gen(), "m", tool_meta={"apply_patch": {"name": "apply_patch", "custom": True, "namespace": None}}
    ):
        name = None
        for line in raw.splitlines():
            if line.startswith("event: "):
                name = line[7:]
            elif line.startswith("data: "):
                parsed.append((name, json.loads(line[6:])))

    names = [n for n, _ in parsed]
    assert "response.custom_tool_call_input.delta" in names
    assert "response.custom_tool_call_input.done" in names
    done_ev = dict(parsed)["response.custom_tool_call_input.done"]
    assert "*** Begin Patch" in done_ev["input"]
    assert done_ev["input"] != "{}"


@pytest.mark.asyncio
async def test_responses_stream_closes_unclosed_items_on_premature_eof():
    events = [
        SSEEvent(event="content_block_start", data={
            "type": "content_block_start", "index": 0,
            "content_block": {"type": "text", "text": ""},
        }),
        SSEEvent(event="content_block_delta", data={
            "type": "content_block_delta", "index": 0,
            "delta": {"type": "text_delta", "text": "partial answer"},
        }),
        # Stream ends with NO content_block_stop and NO message_stop!
    ]

    async def _gen():
        for e in events:
            yield e

    parsed = []
    async for raw in anthropic_events_to_responses_stream(_gen(), "m"):
        name = None
        for line in raw.splitlines():
            if line.startswith("event: "):
                name = line[7:]
            elif line.startswith("data: "):
                parsed.append((name, json.loads(line[6:])))

    names = [n for n, _ in parsed]
    assert "response.output_item.done" in names
    completed = parsed[-1][1]["response"]
    assert completed["output"][0]["content"][0]["text"] == "partial answer"


# ---------------------------------------------------------------------------
# 3. Non-stream /v1/responses in stream_mode="stream" & pre-stream HTTP errors
# ---------------------------------------------------------------------------

@patch("proxy.server.provider_router.get_provider")
def test_responses_nonstream_in_stream_mode_never_returns_null(mock_get_provider, monkeypatch):
    monkeypatch.setattr(
        "proxy.routers.responses.get_runtime",
        lambda: {"stream_mode": "stream", "rate_limit_rpm": 0, "rate_limit_max_wait_sec": 120},
    )

    class NarratingProvider:
        async def translate_request(self, req):
            return {}

        async def generate(self, body):
            return AnthropicResponse(
                id="msg_1",
                model="test",
                content=[{"type": "text", "text": "Let me check the files first."}],
                stop_reason="end_turn",
                usage=AnthropicUsage(input_tokens=5, output_tokens=6),
            )

    mock_get_provider.return_value = NarratingProvider()
    res = client.post("/v1/responses", json={
        "model": "gpt-5-codex",
        "input": "check repo",
        "tools": [{"type": "function", "name": "exec_command", "parameters": {"type": "object", "properties": {}}}],
        "stream": False,
    })
    assert res.status_code == 200
    body = res.json()
    assert body is not None
    assert body["object"] == "response"
    assert body["output"][0]["content"][0]["text"] == "Let me check the files first."


@patch("proxy.server.provider_router.get_provider")
def test_responses_passthrough_prestream_404_returns_http_404_json(mock_get_provider, monkeypatch):
    monkeypatch.setattr(
        "proxy.routers.responses.get_runtime",
        lambda: {"stream_mode": "stream", "rate_limit_rpm": 0, "rate_limit_max_wait_sec": 120},
    )

    class NoImageProvider:
        async def translate_request(self, req):
            return {}

        async def stream(self, body):
            raise _http_err(404, '{"error":{"message":"No endpoints found that support image input"}}')
            yield  # pragma: no cover

    mock_get_provider.return_value = NoImageProvider()
    res = client.post("/v1/responses", json={
        "model": "openrouter/nvidia/nemotron:free",
        "input": "see image",
        "stream": True,
    })
    assert res.status_code == 404
    assert "image input" in res.json()["error"]["message"]


def test_v1_models_returns_openai_list():
    res = client.get("/v1/models")
    assert res.status_code == 200
    body = res.json()
    assert body["object"] == "list"
    assert isinstance(body["data"], list)


# ---------------------------------------------------------------------------
# 4. OpenAIBaseProvider & OpenRouter crash/protocol hardening
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_schema_sanitizer_invalid_regex_no_nameerror():
    bad_tools = [{
        "name": "grep",
        "description": "search",
        "input_schema": {
            "type": "object",
            "properties": {"q": {"type": "string", "pattern": r"\p{L}+["}},
        },
    }]
    oai = _anthropic_tools_to_openai(bad_tools)
    assert "pattern" not in oai[0]["function"]["parameters"]["properties"]["q"]

    or_prov = OpenRouterAnthropicProvider(target_model="anthropic/claude-sonnet-4.5")
    req = AnthropicRequest(model="claude", messages=[Message(role="user", content="hi")], tools=bad_tools)
    body = await or_prov.translate_request(req)
    assert "pattern" not in body["tools"][0]["input_schema"]["properties"]["q"]


@pytest.mark.asyncio
@patch("httpx.AsyncClient.stream")
async def test_openai_stream_tolerates_null_tool_calls_nospace_data_and_preserves_thinking_spaces(mock_stream):
    class MockCM:
        async def __aenter__(self):
            resp = MagicMock()
            resp.status_code = 200

            async def aiter_lines():
                # No space after `data:`, null tool_calls, whitespace-only reasoning token,
                # and duplicate index=0 with two distinct call IDs.
                yield 'data:{"choices":[{"delta":{"reasoning_content":"Think","tool_calls":null}}]}'
                yield 'data:{"choices":[{"delta":{"reasoning_content":" ","tool_calls":null}}]}'
                yield 'data:{"choices":[{"delta":{"reasoning_content":"more","tool_calls":null}}]}'
                yield 'data:{"choices":[{"delta":{"tool_calls":[{"index":0,"id":"c1","function":{"name":"a","arguments":"{\\"k\\":1}"}}]}}]}'
                yield 'data:{"choices":[{"delta":{"tool_calls":[{"index":0,"id":"c2","function":{"name":"b","arguments":"{\\"m\\":2}"}}]}}]}'
                yield 'data:{"choices":[{"finish_reason":"tool_calls"}]}'
                yield 'data:[DONE]'

            resp.aiter_lines = aiter_lines
            return resp

        async def __aexit__(self, *a):
            return False

    mock_stream.return_value = MockCM()
    prov = OpenAIBaseProvider(target_model="test", base_url="http://test", api_key="k")
    events = [e async for e in prov.stream({"messages": []})]

    thinking_text = "".join(
        e.data["delta"]["thinking"]
        for e in events
        if e.event == "content_block_delta" and e.data["delta"]["type"] == "thinking_delta"
    )
    assert thinking_text == "Think more"

    tool_starts = [
        (e.data["index"], e.data["content_block"]["name"])
        for e in events
        if e.event == "content_block_start" and e.data["content_block"]["type"] == "tool_use"
    ]
    assert tool_starts == [(1, "a"), (2, "b")]


@pytest.mark.asyncio
async def test_openai_translate_response_does_not_leak_reasoning_on_tool_turn():
    prov = OpenAIBaseProvider(target_model="deepseek-reasoner", base_url="http://test", api_key="k")
    resp = await prov.translate_response({
        "id": "x",
        "choices": [{
            "message": {
                "role": "assistant",
                "content": None,
                "reasoning_content": "secret chain of thought",
                "tool_calls": [{"id": None, "function": {"name": "ls", "arguments": None}}],
            },
            "finish_reason": "tool_calls",
        }],
    })
    types = [b["type"] for b in resp.content]
    assert types == ["thinking", "tool_use"]
    assert resp.content[1]["input"] == {}

    # Empty choices list must not crash with IndexError
    empty = await prov.translate_response({"id": "y", "choices": []})
    assert empty.content == [{"type": "text", "text": ""}]


@pytest.mark.asyncio
async def test_openai_adaptive_thinking_server_tools_and_tool_choice_none():
    prov = OpenAIBaseProvider(target_model="gpt-test", base_url="http://test", api_key="k")
    req = AnthropicRequest.model_validate({
        "model": "claude",
        "messages": [{"role": "user", "content": "hi"}],
        "thinking": {"type": "adaptive", "display": "updates"},
        "output_config": {"effort": "xhigh"},
        "tools": [
            {"type": "web_search_20250305", "name": "web_search"},
            {"name": "Read", "description": "read file", "input_schema": {"type": "object", "properties": {}}},
        ],
        "tool_choice": {"type": "none"},
    })
    body = await prov.translate_request(req)
    assert body["reasoning_effort"] == "xhigh"
    assert [t["function"]["name"] for t in body["tools"]] == ["Read"]
    assert body["tool_choice"] == "none"
    assert "parallel_tool_calls" not in body


def test_think_tag_splitter_preserves_literal_closing_tag_in_code():
    splitter = _ThinkTagSplitter()
    t1, v1 = splitter.feed("Use `</think>` to close the tag.")
    t2, v2 = splitter.flush()
    assert t1 + t2 == ""
    assert v1 + v2 == "Use `</think>` to close the tag."

    splitter2 = _ThinkTagSplitter()
    a1, b1 = splitter2.feed("<thi")
    a2, b2 = splitter2.feed("nk>secret</th")
    a3, b3 = splitter2.feed("ink>visible")
    a4, b4 = splitter2.flush()
    assert a1 + a2 + a3 + a4 == "secret"
    assert b1 + b2 + b3 + b4 == "visible"


# ---------------------------------------------------------------------------
# 5. Anthropic-native shared helpers & count_tokens
# ---------------------------------------------------------------------------

def test_anthropic_wire_body_honors_retry_max_tokens_and_strips_beta_for_shims():
    req = AnthropicRequest.model_validate({
        "model": "claude",
        "max_tokens": 4096,
        "messages": [
            {"role": "user", "content": "hi"},
            {"role": "assistant", "content": [
                {"type": "thinking", "thinking": "unsigned from codex"},
                {"type": "text", "text": "ok"},
            ]},
        ],
        "thinking": {"type": "adaptive", "display": "updates"},
        "output_config": {"effort": "high"},
        "context_management": {"edits": [{"type": "clear_thinking_20251015"}]},
        "tools": [
            {"type": "web_search_20250305", "name": "web_search"},
            {"name": "Read", "input_schema": {"type": "object"}, "defer_loading": True},
        ],
    })
    req._retry_max_tokens = 16384  # type: ignore

    body = anthropic_wire_body(req, strip_beta_fields=True, strip_server_tools=True)
    assert body["max_tokens"] == 16384
    assert "output_config" not in body
    assert "context_management" not in body
    assert body["thinking"]["type"] == "enabled"
    assert "display" not in body["thinking"]
    assert [t["name"] for t in body["tools"]] == ["Read"]
    assert "defer_loading" not in body["tools"][0]
    # Unsigned thinking stripped from assistant turn
    assert body["messages"][1]["content"] == [{"type": "text", "text": "ok"}]


@pytest.mark.asyncio
async def test_anthropic_sse_raises_on_error_event_and_empty_stream():
    class ErrResp:
        async def aiter_lines(self):
            yield 'data:{"type":"error","error":{"type":"invalid_request_error","message":"prompt is too long"}}'

    with pytest.raises(RuntimeError, match="prompt is too long"):
        async for _ in iter_anthropic_sse_lines(ErrResp()):
            pass

    class EmptyResp:
        async def aiter_lines(self):
            if False:
                yield ""

    with pytest.raises(RuntimeError, match="without sending any data"):
        async for _ in iter_anthropic_sse_lines(EmptyResp()):
            pass


def test_anthropic_usage_coerces_null_cache_fields_and_errors_on_200_envelope():
    resp = parse_anthropic_response({
        "id": "msg_1",
        "model": "claude",
        "content": [{"type": "text", "text": "ok"}],
        "usage": {"input_tokens": 10, "output_tokens": 2, "cache_read_input_tokens": None},
    })
    assert resp.usage.cache_read_input_tokens == 0

    with pytest.raises(RuntimeError, match="quota"):
        parse_anthropic_response({"error": {"message": "quota exceeded"}})


def test_count_tokens_includes_tools_and_tool_results_and_handles_null_text():
    res = client.post("/v1/messages/count_tokens", json={
        "model": "claude",
        "messages": [
            {"role": "user", "content": [
                {"type": "text", "text": None},
                {"type": "tool_result", "tool_use_id": "t1", "content": "A" * 4000},
            ]},
        ],
        "tools": [{"name": "Bash", "description": "B" * 2000, "input_schema": {"type": "object", "properties": {}}}],
    })
    assert res.status_code == 200
    assert res.json()["input_tokens"] > 1000


# ---------------------------------------------------------------------------
# 6. Google AI Studio (Gemini) adapter fixes
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_gemini_groups_parallel_tool_results_before_reminder_and_repairs_interrupted():
    prov = GoogleAIStudioProvider(target_model="models/gemini-2.5-pro")
    assert prov._url("generateContent").endswith("/models/gemini-2.5-pro:generateContent")

    req = AnthropicRequest(
        model="gemini",
        messages=[
            Message(role="user", content="read 2 files"),
            Message(role="assistant", content=[
                {"type": "tool_use", "id": "toolu_1", "name": "Read", "input": {"path": "a"}},
                {"type": "tool_use", "id": "toolu_2", "name": "Read", "input": {"path": "b"}},
            ]),
            Message(role="user", content=[
                {"type": "text", "text": "<system-reminder>stay focused</system-reminder>"},
                {"type": "tool_result", "tool_use_id": "toolu_1", "content": "content a"},
                {"type": "tool_result", "tool_use_id": "toolu_2", "content": "content b"},
            ]),
            # Interrupted tool call with no tool_result
            Message(role="assistant", content=[
                {"type": "tool_use", "id": "toolu_3", "name": "Bash", "input": {"cmd": "ls"}},
            ]),
            Message(role="user", content="stop and explain"),
        ],
    )
    body = await prov.translate_request(req)
    contents = body["contents"]

    # Turn 0: user, Turn 1: model(2 functionCalls), Turn 2: user(2 functionResponses in ONE turn),
    # Turn 3: user(<system-reminder>), Turn 4: model(Bash), Turn 5: user(synthetic functionResponse), Turn 6: user(stop)
    assert contents[1]["role"] == "model"
    assert len(contents[1]["parts"]) == 2
    assert contents[2]["role"] == "user"
    assert len(contents[2]["parts"]) == 2
    assert all("functionResponse" in p for p in contents[2]["parts"])
    assert contents[3]["role"] == "user"
    assert contents[3]["parts"][0]["text"] == "<system-reminder>stay focused</system-reminder>"
    assert contents[4]["role"] == "model"
    assert contents[5]["role"] == "user"
    assert "functionResponse" in contents[5]["parts"][0]
    assert contents[6]["role"] == "user"


def test_gemini_schema_sanitizer_handles_nullable_arrays_unions_and_empty_props():
    raw = {
        "type": "object",
        "properties": {
            "path": {"type": ["string", "null"], "format": "path", "pattern": "^/.*"},
            "opt": {"anyOf": [{"type": "integer"}, {"type": "null"}]},
            "empty_after_strip": {"anyOf": [{"const": "a"}]},
            "tags": {"type": "array"},
        },
        "required": ["path", "nonexistent"],
        "$defs": {"x": {}},
    }
    clean = _sanitize_schema_for_gemini(raw)
    assert clean["properties"]["path"]["type"] == "string"
    assert clean["properties"]["path"]["nullable"] is True
    assert "format" not in clean["properties"]["path"]
    assert "pattern" not in clean["properties"]["path"]
    assert clean["properties"]["opt"]["type"] == "integer"
    assert clean["properties"]["opt"]["nullable"] is True
    assert clean["properties"]["empty_after_strip"]["type"] == "string"
    assert clean["properties"]["tags"]["items"] == {"type": "string"}
    assert clean["required"] == ["path"]
    assert "$defs" not in clean


@pytest.mark.asyncio
async def test_gemini_thought_parts_and_prompt_feedback_in_stream():
    prov = GoogleAIStudioProvider(target_model="gemini-2.5-pro")
    resp = await prov.translate_response({
        "candidates": [{
            "content": {"parts": [
                {"text": "internal thought", "thought": True},
                {"text": "final answer"},
            ]},
            "finishReason": "STOP",
        }],
    })
    assert resp.content == [
        {"type": "thinking", "thinking": "internal thought"},
        {"type": "text", "text": "final answer"},
    ]

    class BlockedStream:
        status_code = 200
        async def __aenter__(self): return self
        async def __aexit__(self, *a): return False
        async def aiter_lines(self):
            yield 'data:{"promptFeedback":{"blockReason":"SAFETY"}}'

    class MockClient:
        async def __aenter__(self): return self
        async def __aexit__(self, *a): return False
        def stream(self, *a, **kw): return BlockedStream()

    prov.api_key = "dummy"
    with patch("provider.googleaistudio.adapter.httpx.AsyncClient", return_value=MockClient()):
        with pytest.raises(RuntimeError, match="SAFETY"):
            async for _ in prov.stream({"contents": []}):
                pass


# ---------------------------------------------------------------------------
# 7. Shared reliability layers (context_shrink, errors, turn_detection, etc.)
# ---------------------------------------------------------------------------

def test_context_shrink_keeps_mixed_tool_result_paired_and_preserves_signed_thinking():
    req = AnthropicRequest(
        model="claude",
        messages=[
            Message(role="user", content="turn 1"),
            Message(role="assistant", content=[
                {"type": "tool_use", "id": "t1", "name": "Read", "input": {}},
            ]),
            Message(role="user", content=[
                {"type": "tool_result", "tool_use_id": "t1", "content": "ok"},
                {"type": "text", "text": "<system-reminder>note</system-reminder>"},
            ]),
            Message(role="user", content="turn 2"),
            Message(role="assistant", content=[
                {"type": "thinking", "thinking": "x" * 20000, "signature": "sig_abc"},
                {"type": "text", "text": "done"},
            ]),
        ],
    )
    assert context_shrink.drop_oldest_turns(req) is True
    # Turn 1 + its mixed tool_result+reminder must drop TOGETHER (no leading orphan tool_result!)
    assert req.messages[0].content == "turn 2"

    assert context_shrink.trim_large_text(req, cap=1000) is True
    # Signed thinking block was dropped rather than mutated with stale signature
    assert req.messages[-1].content == [{"type": "text", "text": "done"}]


def test_context_shrink_prunes_long_single_turn_tool_loop():
    msgs = [Message(role="user", content="fix the repo")]
    for i in range(6):
        msgs.append(Message(role="assistant", content=[
            {"type": "tool_use", "id": f"t{i}", "name": "Read", "input": {}},
        ]))
        msgs.append(Message(role="user", content=[
            {"type": "tool_result", "tool_use_id": f"t{i}", "content": f"file {i}"},
        ]))
    req = AnthropicRequest(model="claude", messages=msgs)
    before = len(req.messages)
    assert context_shrink.drop_oldest_turns(req) is True
    assert len(req.messages) < before
    # Original user prompt preserved, no orphan tool_results
    assert req.messages[0].content == "fix the repo"
    assert req.messages[1].role == "assistant"


def test_errors_gemini_array_and_max_tokens_not_context_overflow():
    info = parse_error_payload([{"error": {"code": 400, "message": "Invalid argument", "status": "INVALID_ARGUMENT"}}], status=500)
    assert info.status == 400
    assert info.message == "Invalid argument"

    assert not is_context_length_error("max_tokens exceeds the maximum number of tokens (8192)")
    assert is_context_length_error("input token count exceeds the maximum number of tokens")


def test_turn_detection_codex_compaction_and_image_context_commandcode():
    req = AnthropicRequest(
        model="commandcode/deepseek/deepseek-v4.1-flash",
        system="You are performing a CONTEXT CHECKPOINT COMPACTION for this session.",
        messages=[Message(role="user", content="summarize")],
    )
    assert turn_detection.is_compaction_request(req) is True
    assert image_context.route_key_for("commandcode/deepseek/deepseek-v4.1-flash") == "commandcode"


def test_tool_alias_and_garbled_and_narration_precision():
    assert _resolve_tool_alias("e", {"exec_command"}) is None
    assert _resolve_tool_alias("ex", {"exec_command"}) is None
    assert _resolve_tool_alias("exec", {"exec_command"}) == "exec_command"

    # Markdown table & code block must NOT be flagged as garbled
    md_table = "| File | Status | Notes |\n| --- | --- | --- |\n" + ("| `a.py` | OK | passed |\n" * 10)
    assert not _is_garbled(md_table)

    # Polite closing offer must NOT trigger action narration retry
    assert not looks_like_action_narration("All tests pass. Let me know if you want me to commit.")

    # Text rescue parses JSON-string arguments in <tool_call>
    rescued = _extract_text_tool_calls(
        '<tool_call>{"name": "exec_command", "arguments": "{\\"cmd\\": \\"pwd\\"}"}</tool_call>',
        {"exec_command": {"properties": {"cmd": {"type": "string"}}}},
    )
    assert rescued == [("exec_command", {"cmd": "pwd"})]
