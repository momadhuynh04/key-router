import asyncio
from unittest.mock import AsyncMock, patch

import pytest

from models.anthropic import AnthropicRequest, AnthropicResponse, AnthropicUsage, Message
from models.events import SSEEvent
from proxy import websearch

RSS_XML = """<?xml version="1.0" encoding="utf-8"?>
<rss version="2.0"><channel>
  <title>Bing: python release</title>
  <item>
    <title>Download Python</title>
    <link>https://www.python.org/downloads/</link>
    <description>Latest Python release &amp; downloads.</description>
  </item>
  <item>
    <title>Python docs</title>
    <link>https://docs.python.org/3/</link>
    <description>Official documentation.</description>
  </item>
</channel></rss>
"""

BING_HTML = """
<li class="b_algo">
  <h2><a href="https://www.bing.com/ck/a?!&amp;&amp;p=abc&amp;u=a1aHR0cHM6Ly9leGFtcGxlLmNvbS9h&amp;ntb=1">Example A</a></h2>
  <p>First snippet.</p>
</li>
<li class="b_algo">
  <h2><a href="https://example.org/b">Example B</a></h2>
  <p>Second snippet.</p>
</li>
"""


def _tool_call_events(call_id="call_1", query="python release", name="web_search"):
    return [
        SSEEvent(event="content_block_start", data={
            "type": "content_block_start", "index": 0,
            "content_block": {"type": "tool_use", "id": call_id, "name": name},
        }),
        SSEEvent(event="content_block_delta", data={
            "type": "content_block_delta", "index": 0,
            "delta": {"type": "input_json_delta", "partial_json": '{"query": "%s"}' % query},
        }),
        SSEEvent(event="content_block_stop", data={"type": "content_block_stop", "index": 0}),
        SSEEvent(event="message_stop", data={"type": "message_stop"}),
    ]


def _text_events(text="Done"):
    return [
        SSEEvent(event="content_block_start", data={
            "type": "content_block_start", "index": 0,
            "content_block": {"type": "text", "text": ""},
        }),
        SSEEvent(event="content_block_delta", data={
            "type": "content_block_delta", "index": 0,
            "delta": {"type": "text_delta", "text": text},
        }),
        SSEEvent(event="message_stop", data={"type": "message_stop"}),
    ]


class _FakeProvider:
    def __init__(self, rounds):
        self.rounds = rounds
        self.index = 0
        self.bodies = []

    async def translate_request(self, request):
        return {"messages": len(request.messages)}

    async def stream(self, body):
        self.bodies.append(body)
        events = self.rounds[self.index]
        self.index += 1
        for event in events:
            yield event

    async def generate(self, body):
        self.bodies.append(body)
        response = self.rounds[self.index]
        self.index += 1
        return response


def _request(**overrides):
    payload = {
        "model": "some-model",
        "messages": [Message(role="user", content="what is new in python?")],
        "max_tokens": 512,
    }
    payload.update(overrides)
    return AnthropicRequest(**payload)


def _bash_tool():
    return {"name": "Bash", "input_schema": {"type": "object", "properties": {}}}


def test_bing_rss_parser_reads_results():
    results = websearch._parse_bing_rss(RSS_XML)
    assert results[0] == {
        "title": "Download Python",
        "url": "https://www.python.org/downloads/",
        "snippet": "Latest Python release & downloads.",
    }
    assert len(results) == 2


def test_bing_html_parser_decodes_redirect_urls():
    results = websearch._parse_bing_html(BING_HTML)
    assert [r["title"] for r in results] == ["Example A", "Example B"]
    assert [r["url"] for r in results] == ["https://example.com/a", "https://example.org/b"]
    assert results[0]["snippet"] == "First snippet."


def test_decode_bing_url_handles_plain_and_redirect():
    assert websearch._decode_bing_url("https://example.com/x") == "https://example.com/x"
    encoded = "a1" + __import__("base64").urlsafe_b64encode(b"https://example.com/y").decode().rstrip("=")
    assert websearch._decode_bing_url(
        f"https://www.bing.com/ck/a?foo=1&u={encoded}&ntb=1"
    ) == "https://example.com/y"


def test_enable_replaces_hosted_search_tool():
    request = _request(tools=[{"type": "web_search_20250305", "name": "web_search"}, _bash_tool()])
    websearch.enable(request)
    assert [t.get("name") for t in request.tools] == ["Bash", "web_search"]
    assert request.tools[-1]["input_schema"]["required"] == ["query"]
    assert request.web_search is True


def test_enable_keeps_tools_when_client_offers_no_search():
    request = _request(tools=[_bash_tool()])
    websearch.enable(request)
    assert [t["name"] for t in request.tools] == ["Bash"]
    assert not getattr(request, "web_search", False)


def test_enable_does_not_duplicate_existing_function_tool():
    request = _request(tools=[websearch.search_tool_definition()], web_search=True)
    websearch.enable(request)
    assert [t["name"] for t in request.tools] == ["web_search"]


def test_enable_always_adds_tool_when_client_declares_nothing():
    request = _request(tools=[_bash_tool()])
    websearch.enable(request, always=True)
    assert [t["name"] for t in request.tools] == ["Bash", "web_search"]
    assert request.web_search is True


def test_format_results_lists_sources():
    text = websearch.format_results("q", [{"title": "T", "url": "https://x", "snippet": "S"}])
    assert 'Web search results for "q"' in text
    assert "1. T — https://x" in text
    assert "S" in text


def test_run_calls_handles_empty_query():
    results = asyncio.run(websearch._run_calls([
        {"id": "c1", "name": "web_search", "input": {}},
    ]))
    assert "non-empty" in results["c1"]


def test_search_results_are_cached():
    websearch._cache.clear()
    with patch.object(
        websearch, "_search_results",
        AsyncMock(return_value=([{"title": "T", "url": "https://x", "snippet": "s"}], "bing_rss")),
    ) as search:
        first = asyncio.run(websearch.search("same query"))
        second = asyncio.run(websearch.search("same query"))
    assert first == second == [{"title": "T", "url": "https://x", "snippet": "s"}]
    assert search.await_count == 1


def test_search_falls_back_to_bing_html_and_filters_domains():
    calls = []

    async def fake_fetch(client, backend, query, limit):
        calls.append(backend)
        if backend == "bing_rss":
            raise RuntimeError("rss down")
        return [
            {"title": "Good", "url": "https://docs.python.org/3/", "snippet": "ok"},
            {"title": "Blocked", "url": "https://spam.example/x", "snippet": "bad"},
            {"title": "Other", "url": "https://other.example/x", "snippet": "other"},
        ]

    with patch.object(websearch, "_fetch_backend", fake_fetch):
        results, backend = asyncio.run(
            websearch._search_results(
                "python", 5, allowed_domains=["python.org"], blocked_domains=[]
            )
        )

    assert calls == ["bing_rss", "bing_html"]
    assert backend == "bing_html"
    assert [r["url"] for r in results] == ["https://docs.python.org/3/"]


def test_probe_reports_ok(monkeypatch):
    async def fake_search(query, limit, allowed_domains=None, blocked_domains=None):
        return ([{"title": "T", "url": "https://x", "snippet": "s"}], "bing_rss")

    monkeypatch.setattr(websearch, "_search_results", fake_search)
    status = asyncio.run(websearch.probe())
    assert status["configured"] is True
    assert status["ok"] is True
    assert status["provider"] == "builtin"
    assert status["backend"] == "bing_rss"
    assert status["results"] == 1


def test_probe_reports_error(monkeypatch):
    async def fake_search(*args, **kwargs):
        raise RuntimeError("connection refused")

    monkeypatch.setattr(websearch, "_search_results", fake_search)
    status = asyncio.run(websearch.probe())
    assert status["ok"] is False
    assert "connection refused" in status["error"]


def test_extract_tool_uses_reassembles_streamed_arguments():
    calls = websearch.extract_tool_uses(_tool_call_events(query="rust news"))
    assert calls == [{"id": "call_1", "name": "web_search", "input": {"query": "rust news"}}]


def test_stream_runs_search_and_returns_final_answer():
    request = _request(tools=[websearch.search_tool_definition()], web_search=True)
    provider = _FakeProvider([_tool_call_events(), _text_events("Python 3.15.2")])
    with patch.object(websearch, "search", AsyncMock(return_value=[
        {"title": "Download Python", "url": "https://www.python.org/downloads/", "snippet": "Latest release"},
    ])):
        events = asyncio.run(websearch.run_stream(provider, request, {"messages": 1}))

    assert any(e.data.get("delta", {}).get("text") == "Python 3.15.2" for e in events)
    assert provider.index == 2
    assert request.messages[-2].role == "assistant"
    assert request.messages[-2].content[0]["name"] == "web_search"
    result = request.messages[-1].content[0]
    assert result["type"] == "tool_result"
    assert "https://www.python.org/downloads/" in result["content"]


def test_stream_intercepts_claude_websearch_alias():
    request = _request(tools=[websearch.search_tool_definition()], web_search=True)
    provider = _FakeProvider([
        _tool_call_events(name="WebSearch"),
        _text_events("Answer"),
    ])
    with patch.object(websearch, "search", AsyncMock(return_value=[
        {"title": "T", "url": "https://example.com", "snippet": "S"},
    ])):
        events = asyncio.run(websearch.run_stream(provider, request, {}))

    assert any(e.data.get("delta", {}).get("text") == "Answer" for e in events)
    assert request.messages[-2].content[0]["name"] == "WebSearch"
    assert "https://example.com" in request.messages[-1].content[0]["content"]


def test_stream_leaves_client_tool_calls_alone():
    request = _request(tools=[websearch.search_tool_definition()], web_search=True)
    client_call = [
        SSEEvent(event="content_block_start", data={
            "type": "content_block_start", "index": 0,
            "content_block": {"type": "tool_use", "id": "call_9", "name": "Bash"},
        }),
        SSEEvent(event="message_stop", data={"type": "message_stop"}),
    ]
    provider = _FakeProvider([client_call])
    events = asyncio.run(websearch.run_stream(provider, request, {}))
    assert events == client_call
    assert provider.index == 1
    assert len(request.messages) == 1


def test_stream_mixed_turn_strips_our_tool_call():
    request = _request(tools=[websearch.search_tool_definition()], web_search=True)
    mixed = [
        SSEEvent(event="content_block_start", data={
            "type": "content_block_start", "index": 0,
            "content_block": {"type": "tool_use", "id": "call_bash", "name": "Bash"},
        }),
        SSEEvent(event="content_block_start", data={
            "type": "content_block_start", "index": 1,
            "content_block": {"type": "tool_use", "id": "call_ws", "name": "web_search"},
        }),
        SSEEvent(event="content_block_delta", data={
            "type": "content_block_delta", "index": 1,
            "delta": {"type": "input_json_delta", "partial_json": '{"query": "x"}'},
        }),
        SSEEvent(event="message_stop", data={"type": "message_stop"}),
    ]
    provider = _FakeProvider([mixed])
    with patch.object(websearch, "search", AsyncMock()) as search:
        events = asyncio.run(websearch.run_stream(provider, request, {}))

    assert [e.data.get("index") for e in events if e.data.get("index") is not None] == [0]
    assert provider.index == 1
    search.assert_not_awaited()


def test_generate_mixed_turn_keeps_only_client_tools():
    request = _request(tools=[websearch.search_tool_definition()], web_search=True)
    provider = _FakeProvider([
        AnthropicResponse(
            id="m1", model="m", stop_reason="tool_use",
            content=[
                {"type": "tool_use", "id": "call_bash", "name": "Bash", "input": {"command": "ls"}},
                {"type": "tool_use", "id": "call_ws", "name": "web_search", "input": {"query": "x"}},
            ],
            usage=AnthropicUsage(input_tokens=1, output_tokens=1),
        ),
    ])
    with patch.object(websearch, "search", AsyncMock()) as search:
        response = asyncio.run(websearch.run_generate(provider, request, {}))

    assert [b["name"] for b in response.content] == ["Bash"]
    search.assert_not_awaited()


def test_generate_runs_search_then_answers():
    request = _request(tools=[websearch.search_tool_definition()], web_search=True)
    provider = _FakeProvider([
        AnthropicResponse(
            id="m1", model="m", stop_reason="tool_use",
            content=[{"type": "tool_use", "id": "call_1", "name": "web_search", "input": {"query": "x"}}],
            usage=AnthropicUsage(input_tokens=1, output_tokens=1),
        ),
        AnthropicResponse(
            id="m2", model="m", stop_reason="end_turn",
            content=[{"type": "text", "text": "Answer"}],
            usage=AnthropicUsage(input_tokens=1, output_tokens=1),
        ),
    ])
    with patch.object(websearch, "search", AsyncMock(return_value=[])):
        response = asyncio.run(websearch.run_generate(provider, request, {}))

    assert response.content == [{"type": "text", "text": "Answer"}]
    assert request.messages[-1].content[0]["content"].startswith('No web results found')


def test_citable_url_rejects_relative_and_hostless():
    assert websearch._is_citable_url("https://www.python.org/downloads/")
    assert websearch._is_citable_url("http://127.0.0.1:8888/search")
    assert not websearch._is_citable_url("http:///go/v1/AaJ35_abc")
    assert not websearch._is_citable_url("/static/app.css")
    assert not websearch._is_citable_url("")
    assert not websearch._is_citable_url(None)


def test_claude_side_query_detected_with_domain_filters():
    request = _anthropic_request(
        system="You run a web search for another Claude model, which is waiting on the result. Search once.",
        messages=[Message(
            role="user",
            content=[{"type": "text", "text": "Perform a web search for the query: rust release notes"}],
        )],
        tools=[{
            "type": "web_search_20250305", "name": "web_search",
            "allowed_domains": ["blog.rust-lang.org"],
        }],
    )
    assert websearch.claude_side_query(request) == (
        "rust release notes", ["blog.rust-lang.org"], []
    )
    assert websearch.claude_side_query(_request()) is None


def test_claude_side_query_response_and_events_have_expected_blocks():
    results = [
        {"title": "Rust", "url": "https://www.rust-lang.org/", "snippet": "Latest release"},
    ]
    payload = websearch.claude_side_query_response("kr-claude", "rust", results)
    assert [b["type"] for b in payload.content] == [
        "server_tool_use", "web_search_tool_result", "text",
    ]
    assert payload.content[1]["content"][0]["url"] == "https://www.rust-lang.org/"
    assert "https://www.rust-lang.org/" in payload.content[2]["text"]

    events = websearch.claude_side_query_events("kr-claude", "rust", results)
    types = [e.event for e in events]
    assert types[:2] == ["message_start", "content_block_start"]
    starts = [e.data["content_block"] for e in events if e.event == "content_block_start"]
    assert [b["type"] for b in starts] == [
        "server_tool_use", "web_search_tool_result", "text",
    ]
    assert starts[1]["content"][0]["title"] == "Rust"
    assert types[-1] == "message_stop"


def _anthropic_request(**kwargs):
    payload = {"model": "kr-claude", "max_tokens": 1024, **kwargs}
    return AnthropicRequest(**payload)


def _stream_events(text="Done", stop_reason="end_turn", usage=None, message_start=True):
    events = []
    if message_start:
        events.append(SSEEvent(event="message_start", data={
            "type": "message_start", "message": {"usage": {"input_tokens": 5}},
        }))
    events.extend([
        SSEEvent(event="content_block_start", data={
            "type": "content_block_start", "index": 0,
            "content_block": {"type": "text", "text": ""},
        }),
        SSEEvent(event="content_block_delta", data={
            "type": "content_block_delta", "index": 0,
            "delta": {"type": "text_delta", "text": text},
        }),
        SSEEvent(event="content_block_stop", data={"type": "content_block_stop", "index": 0}),
        SSEEvent(event="message_delta", data={
            "type": "message_delta",
            "delta": {"stop_reason": stop_reason},
            "usage": usage or {"output_tokens": 1},
        }),
        SSEEvent(event="message_stop", data={"type": "message_stop"}),
    ])
    return events


def test_stream_with_search_continues_one_message():
    request = _request(tools=[websearch.search_tool_definition()], web_search=True)
    first = [
        SSEEvent(event="message_start", data={"type": "message_start", "message": {"usage": {"input_tokens": 5}}}),
        SSEEvent(event="content_block_start", data={
            "type": "content_block_start", "index": 0,
            "content_block": {"type": "tool_use", "id": "call_ws", "name": "web_search", "input": {}},
        }),
        SSEEvent(event="content_block_delta", data={
            "type": "content_block_delta", "index": 0,
            "delta": {"type": "input_json_delta", "partial_json": '{"query": "python"}'},
        }),
        SSEEvent(event="content_block_stop", data={"type": "content_block_stop", "index": 0}),
        SSEEvent(event="message_delta", data={
            "type": "message_delta", "delta": {"stop_reason": "tool_use"},
            "usage": {"output_tokens": 4},
        }),
        SSEEvent(event="message_stop", data={"type": "message_stop"}),
    ]
    second = _stream_events(
        "Python 3.15", usage={"input_tokens": 20, "output_tokens": 7}
    )
    provider = _FakeProvider([first, second])

    async def collect():
        return [event async for event in websearch.stream_with_search(provider, request)]

    with patch.object(websearch, "search", AsyncMock(return_value=[
        {"title": "Python", "url": "https://www.python.org/", "snippet": "news"},
    ])) as search:
        events = asyncio.run(collect())

    search.assert_awaited_once()
    assert provider.index == 2
    assert [e.event for e in events].count("message_start") == 1
    assert [e.event for e in events].count("message_stop") == 1
    assert all(
        not (e.event == "content_block_start" and
             (e.data.get("content_block") or {}).get("name") == "web_search")
        for e in events
    )
    starts = [e.data["index"] for e in events if e.event == "content_block_start"]
    assert starts == [0]
    assert any(
        e.event == "content_block_delta" and
        (e.data.get("delta") or {}).get("text") == "Python 3.15"
        for e in events
    )
    final_delta = [e for e in events if e.event == "message_delta"][-1]
    assert final_delta.data["delta"]["stop_reason"] == "end_turn"
    assert final_delta.data["usage"]["input_tokens"] == 20
    assert request.messages[-2].role == "assistant"
    assert request.messages[-1].content[0]["tool_use_id"] == "call_ws"


def test_stream_with_search_keeps_normal_stream_intact():
    request = _request(tools=[websearch.search_tool_definition()], web_search=True)
    provider = _FakeProvider([_stream_events("hello", usage={"input_tokens": 9, "output_tokens": 2})])

    async def collect():
        return [event async for event in websearch.stream_with_search(provider, request)]

    events = asyncio.run(collect())
    assert [e.event for e in events] == [
        "message_start", "content_block_start", "content_block_delta",
        "content_block_stop", "message_delta", "message_stop",
    ]
    delta = next(e for e in events if e.event == "content_block_delta")
    assert delta.data["delta"]["text"] == "hello"
    final = next(e for e in events if e.event == "message_delta")
    assert final.data["usage"] == {"input_tokens": 9, "output_tokens": 2}


def test_stream_with_search_mixed_turn_keeps_client_tool():
    request = _request(tools=[websearch.search_tool_definition()], web_search=True)
    mixed = [
        SSEEvent(event="message_start", data={"type": "message_start", "message": {"usage": {"input_tokens": 5}}}),
        SSEEvent(event="content_block_start", data={
            "type": "content_block_start", "index": 0,
            "content_block": {"type": "tool_use", "id": "call_bash", "name": "Bash", "input": {}},
        }),
        SSEEvent(event="content_block_stop", data={"type": "content_block_stop", "index": 0}),
        SSEEvent(event="content_block_start", data={
            "type": "content_block_start", "index": 1,
            "content_block": {"type": "tool_use", "id": "call_ws", "name": "web_search", "input": {}},
        }),
        SSEEvent(event="content_block_stop", data={"type": "content_block_stop", "index": 1}),
        SSEEvent(event="message_delta", data={
            "type": "message_delta", "delta": {"stop_reason": "tool_use"},
            "usage": {"output_tokens": 2},
        }),
        SSEEvent(event="message_stop", data={"type": "message_stop"}),
    ]
    provider = _FakeProvider([mixed])

    async def collect():
        return [event async for event in websearch.stream_with_search(provider, request)]

    with patch.object(websearch, "search", AsyncMock()) as search:
        events = asyncio.run(collect())

    search.assert_not_awaited()
    assert provider.index == 1
    names = [
        (e.data.get("content_block") or {}).get("name")
        for e in events if e.event == "content_block_start"
    ]
    assert names == ["Bash"]
    final = next(e for e in events if e.event == "message_delta")
    assert final.data["delta"]["stop_reason"] == "tool_use"


def test_search_tool_name_is_distinct():
    assert websearch.SEARCH_TOOL_NAME == "web_search"
    assert "web_search_xng" in websearch.SEARCH_TOOL_NAMES
    assert websearch.search_tool_definition()["name"] == "web_search"
