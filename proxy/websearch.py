"""Keyword web search executed inside key-router.

There is no search-API key and no self-hosted instance to maintain: the query goes
to the built-in Bing RSS endpoint, with Bing's HTML results as a fallback. The
model decides when to search through a normal ``web_search`` function tool that
this proxy intercepts. The client never sees the tool call — it only gets the
finished answer.

Flow (both ingresses):

    model emits tool_use(web_search, {"query": ...})
      → proxy runs the search, appends a tool_result to the request
      → proxy re-calls the provider and returns only the final answer

Claude Code's own ``WebSearch`` tool runs a small side query against the model
with the hosted ``web_search_20250305`` tool; that request is answered directly
from the same backend with the ``server_tool_use`` / ``web_search_tool_result``
blocks Claude Code expects, so it works without another model round-trip.

A request may search at most MAX_SEARCHES_PER_REQUEST times; after that the tool
is withdrawn and the model must answer with the context it already has.
"""

import base64
import html
import json
import re
import time
import uuid
import xml.etree.ElementTree as ET
from html.parser import HTMLParser
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import parse_qs, unquote, urlparse

import httpx

from config.logging import log_warn, logger
from models.anthropic import AnthropicRequest, AnthropicResponse, AnthropicUsage, Message
from models.events import SSEEvent

SEARCH_TOOL_NAME = "web_search"
SEARCH_TOOL_NAMES = {SEARCH_TOOL_NAME, "web_search_xng", "websearch"}
MAX_SEARCHES_PER_REQUEST = 3
MAX_RESULTS = 5
MAX_CACHE_ENTRIES = 128
CACHE_TTL_SECONDS = 600

BING_SEARCH_URL = "https://www.bing.com/search"
BACKENDS = ("bing_rss", "bing_html")

CLAUDE_SIDE_QUERY_SYSTEM = "You run a web search for another Claude model"
CLAUDE_SIDE_QUERY_USER_PREFIX = "Perform a web search for the query:"

_USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
)

_cache: Dict[str, Tuple[float, List[Dict[str, str]]]] = {}


def configured() -> bool:
    """The built-in search backend is always available."""
    return True


def search_tool_definition() -> Dict[str, Any]:
    return {
        "name": SEARCH_TOOL_NAME,
        "description": (
            "Search the web for current information. Use it when the answer depends "
            "on recent events, versions, prices or documentation you are not sure "
            "about. Returns the top results with title, URL and snippet."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "Search keywords"},
            },
            "required": ["query"],
        },
    }


def is_hosted_search(tool: Dict[str, Any]) -> bool:
    """True for a client-declared hosted search tool (Codex ``web_search``,
    Anthropic ``web_search_20250305``) — it is not a function tool we can forward."""
    return str(tool.get("type", "")).startswith("web_search")


def _is_citable_url(url: str) -> bool:
    if not isinstance(url, str):
        return False
    parsed = urlparse(url)
    return parsed.scheme in ("http", "https") and bool(parsed.netloc)


def _is_search_name(name: str) -> bool:
    return str(name or "").strip().lower() in SEARCH_TOOL_NAMES


def enable(anthropic_request: AnthropicRequest, always: bool = False) -> None:
    """Swap a client-declared hosted search tool for the proxy's own function tool."""
    tools = [t for t in (anthropic_request.tools or []) if isinstance(t, dict)]
    kept = [t for t in tools if not is_hosted_search(t)]
    stripped = len(kept) != len(tools)
    anthropic_request.tools = kept or None
    if not configured() or not (always or stripped):
        return
    appendable = list(anthropic_request.tools or [])
    if not any(t.get("name") == SEARCH_TOOL_NAME for t in appendable):
        appendable.append(search_tool_definition())
    anthropic_request.tools = appendable
    anthropic_request.web_search = True


def _clean_text(value: Optional[str], limit: int = 500) -> str:
    text = html.unescape(value or "")
    text = re.sub(r"<[^>]+>", " ", text)
    text = " ".join(text.split())
    return text[:limit] + "…" if len(text) > limit else text


def _normalize_domains(domains: Optional[List[str]]) -> List[str]:
    out: List[str] = []
    for raw in domains or []:
        if not isinstance(raw, str):
            continue
        value = raw.strip().lower()
        if not value:
            continue
        if "://" in value:
            value = urlparse(value).hostname or ""
        value = value.lstrip("*.").rstrip(".")
        if value and value not in out:
            out.append(value)
    return out


def _domain_allowed(url: str, allowed: List[str], blocked: List[str]) -> bool:
    host = (urlparse(url).hostname or "").lower()
    if not host:
        return False

    def matches(domain: str) -> bool:
        return host == domain or host.endswith("." + domain)

    if any(matches(domain) for domain in blocked):
        return False
    if allowed and not any(matches(domain) for domain in allowed):
        return False
    return True


def _decode_bing_url(raw: str) -> str:
    url = html.unescape(raw or "").strip()
    if not url:
        return ""
    if url.startswith("//"):
        url = "https:" + url
    if "/ck/a" not in url:
        return url
    values = parse_qs(urlparse(url).query).get("u") or []
    if not values:
        return url
    target = values[0]
    if target.startswith("a1"):
        encoded = target[2:]
        encoded += "=" * ((4 - len(encoded) % 4) % 4)
        try:
            return base64.urlsafe_b64decode(encoded).decode("utf-8", "replace")
        except Exception:
            return url
    return unquote(target) if target.startswith(("http://", "https://")) else url


def _parse_bing_rss(text: str, limit: int = 10) -> List[Dict[str, str]]:
    root = ET.fromstring(text)
    results: List[Dict[str, str]] = []
    for item in root.findall(".//item"):
        title = _clean_text(item.findtext("title"), 250)
        url = (item.findtext("link") or "").strip()
        snippet = _clean_text(item.findtext("description"))
        if title and url:
            results.append({"title": title, "url": url, "snippet": snippet})
        if len(results) >= limit:
            break
    return results


class _BingHtmlParser(HTMLParser):
    """Extract the ``li.b_algo`` results from Bing's HTML result page."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.results: List[Dict[str, str]] = []
        self._in_item = False
        self._in_heading = False
        self._capture: Optional[str] = None
        self._buffer: List[str] = []
        self._current: Optional[Dict[str, str]] = None
        self._title_done = False
        self._snippet_done = False

    def handle_starttag(self, tag: str, attrs: List[Tuple[str, Optional[str]]]) -> None:
        attributes = dict(attrs)
        classes = (attributes.get("class") or "").split()
        if tag == "li" and "b_algo" in classes:
            self._current = {"title": "", "url": "", "snippet": ""}
            self.results.append(self._current)
            self._in_item = True
            self._title_done = False
            self._snippet_done = False
        elif self._in_item and tag == "h2":
            self._in_heading = True
        elif self._in_item and self._in_heading and tag == "a" and not self._title_done:
            self._current["url"] = _decode_bing_url(attributes.get("href") or "")
            self._capture = "title"
            self._buffer = []
        elif self._in_item and tag == "p" and not self._snippet_done and not self._in_heading:
            self._capture = "snippet"
            self._buffer = []

    def handle_data(self, data: str) -> None:
        if self._capture:
            self._buffer.append(data)

    def handle_endtag(self, tag: str) -> None:
        if not self._in_item:
            return
        if tag == "a" and self._capture == "title":
            self._current["title"] = _clean_text("".join(self._buffer), 250)
            self._capture = None
            self._title_done = True
        elif tag == "p" and self._capture == "snippet":
            text = _clean_text("".join(self._buffer), 500)
            if text and not self._current["snippet"]:
                self._current["snippet"] = text
            self._capture = None
            self._snippet_done = True
        elif tag == "h2":
            self._in_heading = False
        elif tag == "li":
            self._in_item = False
            self._in_heading = False
            self._capture = None
            self._current = None


def _parse_bing_html(text: str, limit: int = 10) -> List[Dict[str, str]]:
    parser = _BingHtmlParser()
    parser.feed(text)
    return [
        result for result in parser.results
        if result["title"] and result["url"]
    ][:limit]


async def _fetch_backend(
    client: httpx.AsyncClient, backend: str, query: str, limit: int
) -> List[Dict[str, str]]:
    params = {"q": query}
    if backend == "bing_rss":
        params["format"] = "rss"
    headers = {
        "User-Agent": _USER_AGENT,
        "Accept-Language": "en-US,en;q=0.9",
        "Accept": (
            "text/html,application/xhtml+xml,application/xml;q=0.9,"
            "image/avif,image/webp,*/*;q=0.8"
        ),
        "Sec-Fetch-Dest": "document",
        "Sec-Fetch-Mode": "navigate",
        "Sec-Fetch-Site": "none",
        "Upgrade-Insecure-Requests": "1",
    }
    response = await client.get(BING_SEARCH_URL, params=params, headers=headers)
    response.raise_for_status()
    if backend == "bing_rss":
        return _parse_bing_rss(response.text, limit)
    return _parse_bing_html(response.text, limit)


async def _search_results(
    query: str,
    limit: int,
    allowed_domains: Optional[List[str]] = None,
    blocked_domains: Optional[List[str]] = None,
) -> Tuple[List[Dict[str, str]], str]:
    allowed = _normalize_domains(allowed_domains)
    blocked = _normalize_domains(blocked_domains)
    errors: List[str] = []
    async with httpx.AsyncClient(
        timeout=httpx.Timeout(12.0, connect=5.0),
        follow_redirects=True,
    ) as client:
        for backend in BACKENDS:
            try:
                raw = await _fetch_backend(client, backend, query, max(limit * 2, 10))
                parsed = [
                    result for result in raw
                    if _is_citable_url(result.get("url", ""))
                ]
                usable = [
                    result for result in parsed
                    if _domain_allowed(result["url"], allowed, blocked)
                ]
                dropped = len(raw) - len(parsed)
                if dropped:
                    log_warn(
                        f"[🌐] Dropped {dropped} result(s) without an absolute URL for {query!r}"
                    )
                if usable:
                    return usable[:limit], backend
            except Exception as exc:
                errors.append(f"{backend}: {exc}")
                log_warn(f"[🌐] {backend} search failed for {query!r}: {exc}")
    if errors:
        raise RuntimeError("; ".join(errors))
    return [], ""


async def probe() -> Dict[str, Any]:
    """Run a real search so the dashboard can show whether the backend works."""
    status: Dict[str, Any] = {
        "configured": True,
        "ok": False,
        "provider": "builtin",
        "backends": list(BACKENDS),
        "backend": "",
        "latency_ms": None,
        "results": 0,
        "error": "",
    }
    started = time.monotonic()
    try:
        results, backend = await _search_results("key-router availability check", 3)
        status["latency_ms"] = int((time.monotonic() - started) * 1000)
        status["results"] = len(results)
        status["backend"] = backend
        if results:
            status["ok"] = True
        else:
            status["error"] = "Search backends returned no usable results"
    except Exception as exc:
        status["latency_ms"] = int((time.monotonic() - started) * 1000)
        status["error"] = f"{exc.__class__.__name__}: {exc}"
    return status


async def search(
    query: str,
    limit: int = MAX_RESULTS,
    allowed_domains: Optional[List[str]] = None,
    blocked_domains: Optional[List[str]] = None,
) -> List[Dict[str, str]]:
    """Search the web and return up to `limit` results (title, url, snippet)."""
    key = query.strip().lower()
    if not key:
        return []
    cache_key = "|".join([
        key,
        ",".join(sorted(_normalize_domains(allowed_domains))),
        ",".join(sorted(_normalize_domains(blocked_domains))),
    ])
    cached = _cache.get(cache_key)
    if cached and time.monotonic() - cached[0] < CACHE_TTL_SECONDS:
        return cached[1]
    try:
        results, backend = await _search_results(
            query, limit, allowed_domains, blocked_domains
        )
    except Exception as exc:
        log_warn(f"[🌐] web search failed for {query!r}: {exc}")
        return []
    if results:
        if len(_cache) >= MAX_CACHE_ENTRIES:
            _cache.pop(next(iter(_cache)))
        _cache[cache_key] = (time.monotonic(), results)
        logger.info(f"[🌐] web search {query!r} → {len(results)} result(s) ({backend})")
    return results


def format_results(query: str, results: List[Dict[str, str]]) -> str:
    if not results:
        return f'No web results found for "{query}".'
    lines = [f'Web search results for "{query}":']
    for index, result in enumerate(results, 1):
        lines.append(f"{index}. {result['title']} — {result['url']}")
        if result.get("snippet"):
            lines.append(f"   {result['snippet']}")
    return "\n".join(lines)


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


def _request_system_text(request: AnthropicRequest) -> str:
    return _content_text(request.system)


def _request_user_text(request: AnthropicRequest) -> str:
    for message in reversed(request.messages or []):
        if message.role == "user":
            return _content_text(message.content)
    return ""


def claude_side_query(
    request: AnthropicRequest,
) -> Optional[Tuple[str, List[str], List[str]]]:
    """Detect Claude Code's hosted-search side query and return its query/domain filters."""
    system_text = _request_system_text(request)
    user_text = _request_user_text(request)
    hosted = any(
        isinstance(tool, dict) and str(tool.get("type", "")).startswith("web_search")
        for tool in (request.tools or [])
    )
    side_marker = (
        CLAUDE_SIDE_QUERY_SYSTEM in system_text
        or (CLAUDE_SIDE_QUERY_USER_PREFIX in user_text and hosted)
    )
    if not side_marker:
        return None
    index = user_text.rfind(CLAUDE_SIDE_QUERY_USER_PREFIX)
    if index == -1:
        return None
    query = user_text[index + len(CLAUDE_SIDE_QUERY_USER_PREFIX):].strip()
    query = query.splitlines()[0].strip() if query else ""
    if not query:
        return None
    allowed: List[str] = []
    blocked: List[str] = []
    for tool in request.tools or []:
        if isinstance(tool, dict) and str(tool.get("type", "")).startswith("web_search"):
            allowed = tool.get("allowed_domains") or []
            blocked = tool.get("blocked_domains") or []
            break
    return query, allowed, blocked


def _side_query_summary(query: str, results: List[Dict[str, str]]) -> str:
    if not results:
        return f'No web search results found for "{query}".'
    lines = [f'Search results for "{query}":']
    for index, result in enumerate(results, 1):
        lines.append(f"{index}. {result['title']} — {result['url']}")
        if result.get("snippet"):
            lines.append(f"   {result['snippet']}")
    return "\n".join(lines)


def _side_query_blocks(query: str, results: List[Dict[str, str]]) -> List[Dict[str, Any]]:
    tool_id = f"srvtoolu_{uuid.uuid4().hex[:24]}"
    result_items = [
        {
            "type": "web_search_result",
            "url": result["url"],
            "title": result["title"],
            "snippet": result.get("snippet", ""),
        }
        for result in results
    ]
    return [
        {
            "type": "server_tool_use",
            "id": tool_id,
            "name": "web_search",
            "input": {"query": query},
        },
        {
            "type": "web_search_tool_result",
            "tool_use_id": tool_id,
            "content": result_items,
        },
        {
            "type": "text",
            "text": _side_query_summary(query, results),
        },
    ]


def claude_side_query_response(
    model: str, query: str, results: List[Dict[str, str]]
) -> AnthropicResponse:
    blocks = _side_query_blocks(query, results)
    summary = blocks[-1]["text"]
    return AnthropicResponse(
        id=f"msg_{uuid.uuid4().hex[:24]}",
        model=model,
        content=blocks,
        stop_reason="end_turn",
        usage=AnthropicUsage(
            input_tokens=max(1, len(query.split()) * 2),
            output_tokens=max(1, len(summary) // 4),
        ),
    )


def claude_side_query_events(
    model: str, query: str, results: List[Dict[str, str]]
) -> List[SSEEvent]:
    blocks = _side_query_blocks(query, results)
    server_tool_use, search_result, text_block = blocks
    msg_id = f"msg_{uuid.uuid4().hex[:24]}"
    summary = text_block["text"]
    events = [
        SSEEvent(event="message_start", data={
            "type": "message_start",
            "message": {
                "id": msg_id, "type": "message", "role": "assistant",
                "content": [], "model": model,
                "stop_reason": None, "stop_sequence": None,
                "usage": {"input_tokens": max(1, len(query.split()) * 2), "output_tokens": 0},
            },
        }),
        SSEEvent(event="content_block_start", data={
            "type": "content_block_start", "index": 0,
            "content_block": {
                "type": "server_tool_use",
                "id": server_tool_use["id"],
                "name": server_tool_use["name"],
                "input": {},
            },
        }),
        SSEEvent(event="content_block_delta", data={
            "type": "content_block_delta", "index": 0,
            "delta": {
                "type": "input_json_delta",
                "partial_json": json.dumps({"query": query}, ensure_ascii=False),
            },
        }),
        SSEEvent(event="content_block_stop", data={
            "type": "content_block_stop", "index": 0,
        }),
        SSEEvent(event="content_block_start", data={
            "type": "content_block_start", "index": 1,
            "content_block": search_result,
        }),
        SSEEvent(event="content_block_stop", data={
            "type": "content_block_stop", "index": 1,
        }),
        SSEEvent(event="content_block_start", data={
            "type": "content_block_start", "index": 2,
            "content_block": {"type": "text", "text": ""},
        }),
        SSEEvent(event="content_block_delta", data={
            "type": "content_block_delta", "index": 2,
            "delta": {"type": "text_delta", "text": summary},
        }),
        SSEEvent(event="content_block_stop", data={
            "type": "content_block_stop", "index": 2,
        }),
        SSEEvent(event="message_delta", data={
            "type": "message_delta",
            "delta": {"stop_reason": "end_turn", "stop_sequence": None},
            "usage": {"output_tokens": max(1, len(summary) // 4)},
        }),
        SSEEvent(event="message_stop", data={"type": "message_stop"}),
    ]
    return events


def extract_tool_uses(events: List[SSEEvent]) -> List[Dict[str, Any]]:
    """Collect tool_use blocks from a buffered Anthropic SSE stream."""
    pending: Dict[Any, Dict[str, Any]] = {}
    order: List[Any] = []
    for event in events:
        data = event.data
        event_type = data.get("type")
        if event_type == "content_block_start":
            block = data.get("content_block") or {}
            if block.get("type") == "tool_use":
                index = data.get("index")
                pending[index] = {
                    "id": block.get("id", ""),
                    "name": block.get("name", ""),
                    "partial": "",
                }
                order.append(index)
        elif event_type == "content_block_delta":
            delta = data.get("delta") or {}
            if delta.get("type") == "input_json_delta":
                entry = pending.get(data.get("index"))
                if entry is not None:
                    entry["partial"] += delta.get("partial_json") or ""
    calls = []
    for index in order:
        entry = pending[index]
        try:
            payload = json.loads(entry["partial"]) if entry["partial"].strip() else {}
        except json.JSONDecodeError:
            payload = {}
        calls.append({
            "id": entry["id"],
            "name": entry["name"],
            "input": payload if isinstance(payload, dict) else {},
        })
    return calls


def response_tool_uses(response: AnthropicResponse) -> List[Dict[str, Any]]:
    return [
        {"id": b.get("id", ""), "name": b.get("name", ""), "input": b.get("input") or {}}
        for b in response.content
        if isinstance(b, dict) and b.get("type") == "tool_use"
    ]


def _search_calls(calls: List[Dict[str, Any]]) -> Tuple[List[Dict[str, Any]], bool]:
    ours = [call for call in calls if _is_search_name(call["name"])]
    return ours, bool(ours) and len(ours) != len(calls)


def _drop_search_blocks(events: List[SSEEvent]) -> List[SSEEvent]:
    ours = set()
    for event in events:
        if event.data.get("type") == "content_block_start":
            block = event.data.get("content_block") or {}
            if block.get("type") == "tool_use" and _is_search_name(block.get("name")):
                ours.add(event.data.get("index"))
    if not ours:
        return events
    return [
        event for event in events
        if not (
            event.data.get("type") in ("content_block_start", "content_block_delta", "content_block_stop")
            and event.data.get("index") in ours
        )
    ]


def _without_search_blocks(response: AnthropicResponse) -> AnthropicResponse:
    response.content = [
        block for block in response.content
        if not (block.get("type") == "tool_use" and _is_search_name(block.get("name")))
    ]
    return response


async def _run_calls(calls: List[Dict[str, Any]]) -> Dict[str, str]:
    results: Dict[str, str] = {}
    for call in calls:
        query = str((call.get("input") or {}).get("query") or "").strip()
        if not query:
            results[call["id"]] = f"{SEARCH_TOOL_NAME} needs a non-empty `query`."
            continue
        found = await search(query)
        results[call["id"]] = format_results(query, found)
    return results


def _append_exchange(
    anthropic_request: AnthropicRequest, calls: List[Dict[str, Any]], results: Dict[str, str]
) -> None:
    anthropic_request.messages.append(Message(role="assistant", content=[
        {"type": "tool_use", "id": call["id"], "name": call["name"], "input": call["input"]}
        for call in calls
    ]))
    anthropic_request.messages.append(Message(role="user", content=[
        {"type": "tool_result", "tool_use_id": call["id"], "content": results[call["id"]]}
        for call in calls
    ]))


def _withdraw(anthropic_request: AnthropicRequest) -> None:
    anthropic_request.tools = [
        t for t in (anthropic_request.tools or []) if t.get("name") != SEARCH_TOOL_NAME
    ]
    note = (
        "The web search budget for this turn is exhausted. Answer now with the results "
        f"you already have; do not call {SEARCH_TOOL_NAME} again."
    )
    if isinstance(anthropic_request.system, list):
        anthropic_request.system.append({"type": "text", "text": note})
    else:
        anthropic_request.system = ((anthropic_request.system or "") + "\n\n" + note).strip()


async def stream_with_search(provider, anthropic_request: AnthropicRequest):
    """Stream provider events live, intercepting only our search tool calls.

    A round that calls the proxy search tool is suppressed on the wire and
    answered by re-calling the provider, continuing the same client message.
    Normal turns still stream token-by-token.
    """
    from proxy.context_recovery import stream_with_context_recovery

    used = 0
    message_started = False
    next_index = 0

    while True:
        raw_to_out: Dict[Any, int] = {}
        search_blocks: Dict[Any, Dict[str, Any]] = {}
        search_calls: List[Dict[str, Any]] = []
        client_tools = 0
        round_start_usage: Dict[str, Any] = {}
        round_usage: Dict[str, Any] = {}
        round_stop_reason: Optional[str] = None

        async for event in stream_with_context_recovery(provider, anthropic_request):
            data = event.data
            event_type = data.get("type")

            if event_type == "message_start":
                usage = (data.get("message") or {}).get("usage") or {}
                if isinstance(usage, dict):
                    round_start_usage = dict(usage)
                if not message_started:
                    message_started = True
                    yield event
                continue

            if event_type == "content_block_start":
                block = data.get("content_block") or {}
                raw_index = data.get("index", 0)
                if block.get("type") == "tool_use" and _is_search_name(block.get("name")):
                    search_blocks[raw_index] = {
                        "id": block.get("id", ""),
                        "name": block.get("name", ""),
                        "partial": "",
                    }
                    continue
                out_index = next_index
                next_index += 1
                raw_to_out[raw_index] = out_index
                if block.get("type") == "tool_use":
                    client_tools += 1
                yield SSEEvent(
                    event=event.event,
                    data={**data, "index": out_index},
                ) if raw_index != out_index else event
                continue

            if event_type == "content_block_delta":
                raw_index = data.get("index", 0)
                if raw_index in search_blocks:
                    delta = data.get("delta") or {}
                    if delta.get("type") == "input_json_delta":
                        search_blocks[raw_index]["partial"] += delta.get("partial_json") or ""
                    continue
                if raw_index in raw_to_out:
                    out_index = raw_to_out[raw_index]
                    yield SSEEvent(
                        event=event.event,
                        data={**data, "index": out_index},
                    ) if raw_index != out_index else event
                continue

            if event_type == "content_block_stop":
                raw_index = data.get("index", 0)
                if raw_index in search_blocks:
                    block = search_blocks.pop(raw_index)
                    try:
                        payload = json.loads(block["partial"]) if block["partial"].strip() else {}
                    except json.JSONDecodeError:
                        payload = {}
                    search_calls.append({
                        "id": block["id"],
                        "name": block["name"],
                        "input": payload if isinstance(payload, dict) else {},
                    })
                    continue
                if raw_index in raw_to_out:
                    out_index = raw_to_out.pop(raw_index)
                    yield SSEEvent(
                        event=event.event,
                        data={**data, "index": out_index},
                    ) if raw_index != out_index else event
                continue

            if event_type == "message_delta":
                usage = data.get("usage") or {}
                if isinstance(usage, dict):
                    round_usage = dict(usage)
                reason = (data.get("delta") or {}).get("stop_reason")
                if reason:
                    round_stop_reason = reason
                continue

            if event_type == "message_stop":
                break

            if event_type == "error":
                yield event
                return

            yield event

        if not message_started:
            return

        if search_calls and client_tools == 0 and used < MAX_SEARCHES_PER_REQUEST:
            _append_exchange(anthropic_request, search_calls, await _run_calls(search_calls))
            used += 1
            if used >= MAX_SEARCHES_PER_REQUEST:
                _withdraw(anthropic_request)
            continue

        stop_reason = round_stop_reason or ("tool_use" if client_tools else "end_turn")
        usage = {**round_start_usage, **round_usage}
        yield SSEEvent(event="message_delta", data={
            "type": "message_delta",
            "delta": {"stop_reason": stop_reason or "end_turn", "stop_sequence": None},
            "usage": usage,
        })
        yield SSEEvent(event="message_stop", data={"type": "message_stop"})
        return


async def run_stream(
    provider, anthropic_request: AnthropicRequest, body: Dict[str, Any]
) -> List[SSEEvent]:
    """Buffer a provider stream, running any search calls the model makes."""
    events: List[SSEEvent] = []
    for used in range(MAX_SEARCHES_PER_REQUEST + 1):
        events = [event async for event in provider.stream(body)]
        calls, mixed = _search_calls(extract_tool_uses(events))
        if not calls:
            return events
        if mixed or used == MAX_SEARCHES_PER_REQUEST:
            return _drop_search_blocks(events)
        _append_exchange(anthropic_request, calls, await _run_calls(calls))
        if used + 1 >= MAX_SEARCHES_PER_REQUEST:
            _withdraw(anthropic_request)
        body = await provider.translate_request(anthropic_request)
    return _drop_search_blocks(events)


async def run_generate(
    provider, anthropic_request: AnthropicRequest, body: Dict[str, Any]
) -> AnthropicResponse:
    """Same as run_stream for the non-streaming path."""
    response = await provider.generate(body)
    for used in range(MAX_SEARCHES_PER_REQUEST):
        calls, mixed = _search_calls(response_tool_uses(response))
        if not calls:
            return response
        if mixed:
            return _without_search_blocks(response)
        _append_exchange(anthropic_request, calls, await _run_calls(calls))
        if used + 1 >= MAX_SEARCHES_PER_REQUEST:
            _withdraw(anthropic_request)
        body = await provider.translate_request(anthropic_request)
        response = await provider.generate(body)
    return _without_search_blocks(response)
