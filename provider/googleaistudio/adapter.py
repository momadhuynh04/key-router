from collections import OrderedDict
import json
import uuid
from typing import Any, AsyncIterator, Dict, List, Optional

import httpx

from config.logging import log_warn
from config.secrets import get_builtin_base_url, get_builtin_key
from models.anthropic import AnthropicRequest, AnthropicResponse, AnthropicUsage
from models.events import SSEEvent
from provider.base import BaseProvider, is_anthropic_server_tool
from proxy.image_utils import anthropic_block_to_gemini_part
from proxy.token_estimate import estimate_gemini_tokens

NO_TOOL_RESULT = "[no result: the tool call did not complete]"
_MAX_SIG_CACHE = 2048
_GEMINI_ALLOWED_FORMATS = {"enum", "date-time"}


def _strip_toolu(tid: str) -> str:
    return tid[6:] if tid.startswith("toolu_") else tid


def _ensure_toolu(tid: str) -> str:
    return tid if tid.startswith("toolu_") else f"toolu_{tid}"


def _is_valid_b64(s: str) -> bool:
    return isinstance(s, str) and len(s.strip()) > 10


_THOUGHT_SIG_CACHE: "OrderedDict[str, str]" = OrderedDict()


def _cache_sig(tool_id: str, sig: str) -> None:
    if not tool_id or not sig:
        return
    for key in (tool_id, _strip_toolu(tool_id), _ensure_toolu(tool_id)):
        _THOUGHT_SIG_CACHE[key] = sig
        _THOUGHT_SIG_CACHE.move_to_end(key)
    while len(_THOUGHT_SIG_CACHE) > _MAX_SIG_CACHE:
        _THOUGHT_SIG_CACHE.popitem(last=False)


def _lookup_sig(tool_id: str) -> str:
    if not tool_id:
        return ""
    for key in (tool_id, _strip_toolu(tool_id), _ensure_toolu(tool_id)):
        if key in _THOUGHT_SIG_CACHE:
            _THOUGHT_SIG_CACHE.move_to_end(key)
            return _THOUGHT_SIG_CACHE[key]
    return ""


_DROP_FIELDS = {
    "additionalProperties", "propertyNames", "prefixItems",
    "const", "anyOf", "oneOf", "allOf", "not", "if", "then", "else",
    "contains", "unevaluatedProperties", "unevaluatedItems", "dependentRequired",
    "dependentSchemas", "patternProperties", "exclusiveMinimum", "exclusiveMaximum",
    "$schema", "$id", "$defs", "$ref", "definitions", "contentEncoding", "contentMediaType",
    "encrypted", "pattern", "default", "examples", "title", "uniqueItems",
    "minLength", "maxLength", "minProperties", "maxProperties", "strict",
    "defer_loading",
}


def _extract_union_branch(branches: Any) -> tuple[Optional[Dict[str, Any]], bool]:
    """Pick the first non-null branch from JSON Schema `anyOf`/`oneOf`."""
    if not isinstance(branches, list):
        return None, False
    nullable = False
    chosen: Optional[Dict[str, Any]] = None
    for branch in branches:
        if not isinstance(branch, dict):
            continue
        if branch.get("type") == "null":
            nullable = True
        elif chosen is None:
            chosen = branch
    return chosen, nullable


def _sanitize_schema_for_gemini(obj: Any, *, is_property: bool = False) -> Any:
    if isinstance(obj, dict):
        # Resolve simple nullable unions like {"anyOf": [{"type": "string"}, {"type": "null"}]}
        source = dict(obj)
        inferred_nullable = False
        for union_key in ("anyOf", "oneOf"):
            if union_key in source and "type" not in source:
                chosen, is_null = _extract_union_branch(source[union_key])
                inferred_nullable = inferred_nullable or is_null
                if chosen:
                    merged_branch = dict(chosen)
                    if "description" in source and "description" not in merged_branch:
                        merged_branch["description"] = source["description"]
                    source = merged_branch
                    break

        cleaned: Dict[str, Any] = {}
        for k, v in source.items():
            if k in _DROP_FIELDS:
                continue
            if k == "type" and isinstance(v, list):
                non_null = [t for t in v if isinstance(t, str) and t != "null"]
                if "null" in v:
                    cleaned["nullable"] = True
                cleaned["type"] = non_null[0] if non_null else "string"
                continue
            if k == "format":
                if isinstance(v, str) and v in _GEMINI_ALLOWED_FORMATS:
                    cleaned[k] = v
                continue
            if k == "properties" and isinstance(v, dict):
                cleaned[k] = {
                    pk: _sanitize_schema_for_gemini(pv, is_property=True)
                    for pk, pv in v.items()
                }
                continue
            if k == "items" and isinstance(v, dict):
                cleaned[k] = _sanitize_schema_for_gemini(v, is_property=True)
                continue
            cleaned[k] = _sanitize_schema_for_gemini(v)

        if inferred_nullable:
            cleaned["nullable"] = True

        # Ensure `required` only references properties that exist
        if isinstance(cleaned.get("required"), list) and isinstance(cleaned.get("properties"), dict):
            props = cleaned["properties"]
            valid_req = [r for r in cleaned["required"] if isinstance(r, str) and r in props]
            if valid_req:
                cleaned["required"] = valid_req
            else:
                cleaned.pop("required", None)

        # Gemini: array must have `items` with a valid type
        if cleaned.get("type") == "array":
            items = cleaned.get("items")
            if not isinstance(items, dict) or not items.get("type"):
                cleaned["items"] = {"type": "string"}
            elif items.get("type") == "array" and "items" not in items:
                items["items"] = {"type": "string"}

        # Gemini rejects empty `{}` property/item schemas
        if is_property and not cleaned.get("type") and not cleaned.get("properties"):
            cleaned["type"] = "string"
        if cleaned.get("type") == "object" and "properties" not in cleaned:
            cleaned["properties"] = {}

        return cleaned
    if isinstance(obj, list):
        return [_sanitize_schema_for_gemini(x) for x in obj]
    return obj


def _document_block_to_gemini_part(block: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    source = block.get("source")
    if not isinstance(source, dict):
        return None
    stype = source.get("type")
    if stype == "base64":
        media = source.get("media_type") or "application/pdf"
        data = source.get("data") or ""
        if data:
            return {"inlineData": {"mimeType": media, "data": data}}
    elif stype == "text":
        data = source.get("data") or ""
        if data:
            return {"text": str(data)}
    return None


def _repair_gemini_turns(contents: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Merge adjacent same-role turns while keeping `functionCall` → `functionResponse`
    strictly paired and contiguous as required by Gemini.
    """
    # Step 1: merge consecutive model turns, consecutive functionResponse turns,
    # and consecutive plain-user turns (never merging plain user text into a
    # functionResponse turn).
    merged: List[Dict[str, Any]] = []
    for turn in contents:
        role = turn.get("role")
        parts = list(turn.get("parts") or [])
        if not parts:
            continue
        is_fn_resp = any("functionResponse" in p for p in parts)
        if merged and merged[-1]["role"] == role:
            prev_is_fn_resp = any("functionResponse" in p for p in merged[-1]["parts"])
            if role == "model" or (is_fn_resp and prev_is_fn_resp) or (not is_fn_resp and not prev_is_fn_resp):
                merged[-1]["parts"].extend(parts)
                continue
        merged.append({"role": role, "parts": parts})

    # Step 2: ensure every `model` turn with `functionCall` parts is immediately
    # followed by a `user` turn containing matching `functionResponse` parts.
    repaired: List[Dict[str, Any]] = []
    i = 0
    total = len(merged)
    while i < total:
        turn = merged[i]
        i += 1
        role = turn["role"]
        parts = turn["parts"]
        # Drop leading/orphan functionResponse turns with no preceding functionCall
        if role == "user" and any("functionResponse" in p for p in parts):
            continue
        repaired.append(turn)
        if role != "model":
            continue
        fn_calls = [p["functionCall"] for p in parts if "functionCall" in p]
        if not fn_calls:
            continue

        expected_names = [str(fc.get("name") or "unknown") for fc in fn_calls]
        if i < total and merged[i]["role"] == "user" and any("functionResponse" in p for p in merged[i]["parts"]):
            resp_turn = merged[i]
            i += 1
            fn_resps = [p for p in resp_turn["parts"] if "functionResponse" in p]
            # Pad missing functionResponses if interrupted mid-parallel-call
            if len(fn_resps) < len(expected_names):
                present_names = [p["functionResponse"].get("name") for p in fn_resps]
                remaining = list(expected_names)
                for pn in present_names:
                    if pn in remaining:
                        remaining.remove(pn)
                for missing_name in remaining:
                    fn_resps.append({
                        "functionResponse": {
                            "name": missing_name,
                            "response": {"content": NO_TOOL_RESULT},
                        }
                    })
            repaired.append({"role": "user", "parts": fn_resps})
        else:
            # Interrupted tool call with no tool_result at all
            repaired.append({
                "role": "user",
                "parts": [
                    {
                        "functionResponse": {
                            "name": name,
                            "response": {"content": NO_TOOL_RESULT},
                        }
                    }
                    for name in expected_names
                ],
            })

    if not repaired:
        repaired = [{"role": "user", "parts": [{"text": "Hello"}]}]
    if repaired[0]["role"] == "model":
        repaired.insert(0, {"role": "user", "parts": [{"text": "Hello"}]})
    return repaired


class GoogleAIStudioProvider(BaseProvider):
    def __init__(self, target_model: str):
        super().__init__(target_model)
        self.api_key = get_builtin_key("google")
        self.base_url = get_builtin_base_url("google").rstrip("/")

    def _get_headers(self) -> Dict[str, str]:
        return {
            "x-goog-api-key": self.api_key,
            "Content-Type": "application/json",
        }

    def _url(self, action: str) -> str:
        model = getattr(self, "_effective_model", self.target_model)
        if model.startswith("models/"):
            model = model[len("models/"):]
        return f"{self.base_url}/models/{model}:{action}"

    def _is_gemini_3(self) -> bool:
        return "gemini-3" in self.target_model.lower()

    @staticmethod
    def _map_finish_reason(gemini_reason: str | None, has_tool: bool) -> str | None:
        if gemini_reason == "MAX_TOKENS":
            return "max_tokens"
        if has_tool:
            return "tool_use"
        m = {
            "STOP": "end_turn",
            "SAFETY": "stop_sequence",
            "RECITATION": "stop_sequence",
            "OTHER": "end_turn",
            "FINISH_REASON_UNSPECIFIED": "end_turn",
        }
        if gemini_reason in m:
            return m[gemini_reason]
        return m.get(gemini_reason, gemini_reason) if gemini_reason else None

    async def translate_request(self, req: AnthropicRequest) -> Dict[str, Any]:
        contents: List[Dict[str, Any]] = []
        tool_id_to_name: Dict[str, str] = {}

        for msg in req.messages:
            role = msg.role
            content = msg.content

            if isinstance(content, str):
                gem_role = "model" if role == "assistant" else "user"
                if content:
                    contents.append({"role": gem_role, "parts": [{"text": content}]})
                continue

            if not isinstance(content, list):
                continue

            text_parts: List[str] = []
            media_parts: List[Dict[str, Any]] = []
            tool_results: List[Dict[str, Any]] = []

            for block in content:
                if not isinstance(block, dict):
                    continue
                btype = block.get("type")
                if btype == "text" and block.get("text"):
                    text_parts.append(block["text"])
                elif btype == "image":
                    part = anthropic_block_to_gemini_part(block)
                    if part:
                        media_parts.append(part)
                elif btype == "document":
                    part = _document_block_to_gemini_part(block)
                    if part:
                        media_parts.append(part)
                elif btype == "tool_use":
                    tid = str(block.get("id") or "")
                    if tid:
                        tool_id_to_name[tid] = str(block.get("name") or "")
                elif btype == "tool_result":
                    tool_results.append(block)

            if role == "assistant":
                parts: List[Dict[str, Any]] = []
                for block in content:
                    if not isinstance(block, dict):
                        continue
                    btype = block.get("type")
                    if btype == "text" and block.get("text"):
                        part: Dict[str, Any] = {"text": block["text"]}
                        sig = block.get("thought_signature") or block.get("thoughtSignature") or ""
                        if sig and _is_valid_b64(sig):
                            part["thoughtSignature"] = sig
                        parts.append(part)
                    elif btype == "tool_use":
                        args = block.get("input", {})
                        if not isinstance(args, dict):
                            args = {}
                        fc: Dict[str, Any] = {"name": str(block.get("name") or ""), "args": args}
                        sig2 = (
                            block.get("thought_signature")
                            or block.get("thoughtSignature")
                            or _lookup_sig(str(block.get("id") or ""))
                            or ""
                        )
                        if sig2 and _is_valid_b64(sig2):
                            parts.append({"functionCall": fc, "thoughtSignature": sig2})
                        elif self._is_gemini_3():
                            parts.append({"functionCall": fc, "thoughtSignature": "skip_thought_signature_validator"})
                        else:
                            parts.append({"functionCall": fc})
                if parts:
                    contents.append({"role": "model", "parts": parts})
            elif role == "user":
                # Emit ALL functionResponse parts together in ONE user turn FIRST
                # (immediately following the assistant's functionCall turn), then any
                # trailing user text / <system-reminder> / tool_result images after!
                fn_response_parts: List[Dict[str, Any]] = []
                tool_media_parts: List[Dict[str, Any]] = []
                for tr in tool_results:
                    tid = str(tr.get("tool_use_id") or "")
                    name = tool_id_to_name.get(tid, "")
                    if not name:
                        stripped = _strip_toolu(tid)
                        for k, v in tool_id_to_name.items():
                            if _strip_toolu(k) == stripped:
                                name = v
                                break
                    if not name:
                        name = "unknown"
                    raw = tr.get("content", "")
                    if isinstance(raw, list):
                        raw_texts: List[str] = []
                        for item in raw:
                            if not isinstance(item, dict):
                                continue
                            itype = item.get("type")
                            if itype == "text" and isinstance(item.get("text"), str):
                                raw_texts.append(item["text"])
                            elif itype == "image":
                                img_part = anthropic_block_to_gemini_part(item)
                                if img_part:
                                    tool_media_parts.append(img_part)
                            elif itype == "document":
                                doc_part = _document_block_to_gemini_part(item)
                                if doc_part:
                                    tool_media_parts.append(doc_part)
                        raw = "\n".join(raw_texts)
                    elif raw is None:
                        raw = ""
                    elif not isinstance(raw, str):
                        raw = json.dumps(raw, ensure_ascii=False)
                    if tr.get("is_error") and not raw.startswith("[error]"):
                        raw = f"[error] {raw}" if raw else "[error]"
                    fn_response_parts.append({
                        "functionResponse": {
                            "name": name,
                            "response": {"content": raw},
                        }
                    })
                if fn_response_parts:
                    contents.append({"role": "user", "parts": fn_response_parts})

                user_parts: List[Dict[str, Any]] = []
                if text_parts:
                    user_parts.append({"text": "\n".join(text_parts)})
                user_parts.extend(media_parts)
                if tool_media_parts:
                    if not text_parts:
                        user_parts.append({"text": "[images returned by tool call]"})
                    user_parts.extend(tool_media_parts)
                if user_parts:
                    contents.append({"role": "user", "parts": user_parts})

        merged = _repair_gemini_turns(contents)
        effective_model = self.target_model
        body: Dict[str, Any] = {"contents": merged}
        self._effective_model = effective_model

        if req.system:
            sys_text = req.system
            if isinstance(sys_text, list):
                sys_text = "\n".join(
                    m.get("text", "") for m in sys_text if isinstance(m, dict) and isinstance(m.get("text"), str) and m.get("text")
                )
            if isinstance(sys_text, str) and sys_text.strip():
                body["systemInstruction"] = {"parts": [{"text": sys_text.strip()}]}

        if req.tools:
            decls = []
            for t in req.tools:
                if not isinstance(t, dict) or is_anthropic_server_tool(t):
                    continue
                if not t.get("name"):
                    continue
                raw = t.get("input_schema") or {"type": "object", "properties": {}}
                params = _sanitize_schema_for_gemini(raw)
                if not isinstance(params, dict) or (not params.get("type") and not params.get("properties")):
                    params = {"type": "object", "properties": {}}
                params.setdefault("type", "object")
                if params.get("type") == "object":
                    params.setdefault("properties", {})
                decls.append({
                    "name": str(t.get("name", "")),
                    "description": str(t.get("description") or ""),
                    "parameters": params,
                })
            if decls:
                body["tools"] = [{"functionDeclarations": decls}]

                tc = req.tool_choice
                if isinstance(tc, dict):
                    t = tc.get("type")
                    if t == "none":
                        body["toolConfig"] = {"functionCallingConfig": {"mode": "NONE"}}
                    elif t == "any":
                        body["toolConfig"] = {"functionCallingConfig": {"mode": "ANY"}}
                    elif t == "auto":
                        body["toolConfig"] = {"functionCallingConfig": {"mode": "AUTO"}}
                    elif t == "tool" and tc.get("name"):
                        body["toolConfig"] = {
                            "functionCallingConfig": {"mode": "ANY", "allowedFunctionNames": [tc["name"]]}
                        }

        gen: Dict[str, Any] = {}
        if req.temperature is not None:
            gen["temperature"] = req.temperature
        if req.top_p is not None:
            gen["topP"] = req.top_p
        if req.top_k is not None:
            gen["topK"] = req.top_k
        if req.stop_sequences:
            gen["stopSequences"] = req.stop_sequences
        retry_max = getattr(req, "_retry_max_tokens", None)
        if isinstance(retry_max, int) and retry_max > 0:
            gen["maxOutputTokens"] = retry_max
        elif req.model_fields_set and "max_tokens" in req.model_fields_set and req.max_tokens is not None:
            gen["maxOutputTokens"] = req.max_tokens

        effort = getattr(req, "reasoning_effort", None)
        budget: Optional[int] = None
        if effort and effort in ("low", "medium", "high", "xhigh", "max"):
            budget = {"low": 1024, "medium": 2048, "high": 8192, "xhigh": 16384, "max": 24576}.get(effort, 1024)
        elif req.thinking is not None and req.thinking.type != "disabled":
            if req.thinking.type == "enabled" and req.thinking.budget_tokens:
                budget = max(1024, int(req.thinking.budget_tokens))
            elif req.thinking.type == "adaptive":
                out_cfg = getattr(req, "output_config", None)
                cfg_eff = str((out_cfg or {}).get("effort") or "").lower() if isinstance(out_cfg, dict) else ""
                budget = {"low": 1024, "medium": 2048, "high": 8192, "xhigh": 16384, "max": 24576}.get(cfg_eff, 8192)
        if budget and budget > 0 and ("2.5" in self.target_model or "gemini-3" in self.target_model.lower() or "thinking" in self.target_model.lower()):
            gen["thinkingConfig"] = {"thinkingBudget": budget, "includeThoughts": True}
        elif effort and effort in ("low", "medium", "high", "xhigh"):
            gen["thinkingConfig"] = {"thinkingBudget": budget or 1024}

        if gen:
            body["generationConfig"] = gen

        return body

    async def translate_response(self, data: Dict[str, Any]) -> AnthropicResponse:
        feedback = data.get("promptFeedback") or {}
        if feedback.get("blockReason"):
            reason = feedback.get("blockReason", "BLOCKED")
            raise ValueError(f"Gemini blocked prompt: {reason}")

        candidates = data.get("candidates") or []
        if not candidates:
            raise ValueError(f"Gemini returned no candidates: {json.dumps(data)[:500]}")

        cand = candidates[0]
        raw_finish = cand.get("finishReason")
        content = cand.get("content") or {}
        parts = content.get("parts") or []

        blocks: List[Dict[str, Any]] = []
        for part in parts:
            if not isinstance(part, dict):
                continue
            if "text" in part and part["text"]:
                if part.get("thought") is True:
                    blocks.append({"type": "thinking", "thinking": part["text"]})
                else:
                    blocks.append({"type": "text", "text": part["text"]})
            elif "functionCall" in part:
                fc = part["functionCall"] or {}
                raw_id = fc.get("id") or f"call_{uuid.uuid4().hex[:12]}"
                sig = (
                    fc.get("thoughtSignature")
                    or fc.get("thought_signature")
                    or part.get("thoughtSignature")
                    or part.get("thought_signature")
                    or ""
                )
                tid = _ensure_toolu(str(raw_id))
                if sig:
                    _cache_sig(str(raw_id), sig)
                    _cache_sig(tid, sig)
                blocks.append({
                    "type": "tool_use",
                    "id": tid,
                    "name": str(fc.get("name") or ""),
                    "input": fc.get("args") if isinstance(fc.get("args"), dict) else {},
                })

        if not blocks:
            blocks.append({"type": "text", "text": ""})

        has_tool = any(b["type"] == "tool_use" for b in blocks)
        finish = self._map_finish_reason(raw_finish, has_tool)
        if not finish:
            finish = "tool_use" if has_tool else "end_turn"
        if finish == "max_tokens":
            log_warn(f"[⚠️] Gemini truncated (MAX_TOKENS) model={self.target_model}")

        usage = data.get("usageMetadata") or {}
        anth_usage = AnthropicUsage(
            input_tokens=usage.get("promptTokenCount", 0) or 0,
            output_tokens=usage.get("candidatesTokenCount", 0) or 0,
            cache_read_input_tokens=usage.get("cachedContentTokenCount", 0) or 0,
            reasoning_tokens=usage.get("thoughtsTokenCount", 0) or 0,
        )

        return AnthropicResponse(
            id=f"msg_{data.get('modelVersion', uuid.uuid4().hex)}",
            model=self.target_model,
            content=blocks,
            stop_reason=finish,
            usage=anth_usage,
        )

    async def generate(self, request_body: Dict[str, Any]) -> AnthropicResponse:
        if not self.api_key:
            self.api_key = get_builtin_key("google")
        if not self.api_key:
            raise ValueError("Missing Google API key for googleaistudio provider — add it in Settings")
        async with httpx.AsyncClient(timeout=httpx.Timeout(300.0)) as client:
            resp = await client.post(
                self._url("generateContent"),
                headers=self._get_headers(),
                json=request_body,
            )
            if resp.status_code != 200:
                body_txt = resp.text[:3000]
                log_warn(f"[❌] Gemini generateContent {resp.status_code}: {body_txt}")
            resp.raise_for_status()
            return await self.translate_response(resp.json())

    def _message_start_event(self, msg_id: str, estimated_input_tokens: int) -> SSEEvent:
        return SSEEvent(event="message_start", data={
            "type": "message_start",
            "message": {
                "id": msg_id, "type": "message", "role": "assistant",
                "content": [], "model": self.target_model,
                "stop_reason": None, "stop_sequence": None,
                "usage": {"input_tokens": estimated_input_tokens, "output_tokens": 0},
            },
        })

    async def stream(self, request_body: Dict[str, Any]) -> AsyncIterator[SSEEvent]:
        if not self.api_key:
            self.api_key = get_builtin_key("google")
        if not self.api_key:
            raise ValueError("Missing Google API key for googleaistudio provider — add it in Settings")

        msg_id = f"msg_{uuid.uuid4().hex}"
        estimated_input_tokens = estimate_gemini_tokens(request_body)
        next_block_index = 0
        text_index: Optional[int] = None
        thinking_index: Optional[int] = None
        tool_block_indices: List[int] = []
        upstream_finish: Optional[str] = None
        upstream_usage: Dict[str, Any] = {}
        upstream_error: Optional[str] = None
        seen_data = False
        started = False

        url = self._url("streamGenerateContent") + "?alt=sse"

        async with httpx.AsyncClient(timeout=httpx.Timeout(300.0)) as client:
            async with client.stream("POST", url, headers=self._get_headers(), json=request_body) as response:
                if response.status_code != 200:
                    raw_err = await response.aread()
                    err_body = raw_err.decode("utf-8", errors="replace")[:3000]
                    log_warn(f"[❌] Gemini streamGenerateContent {response.status_code}: {err_body}")
                    response.raise_for_status()
                async for line in response.aiter_lines():
                    if not line or not line.startswith("data:"):
                        continue
                    data_str = line[5:].lstrip()
                    if not data_str:
                        continue
                    if data_str == "[DONE]":
                        break
                    try:
                        chunk = json.loads(data_str)
                    except json.JSONDecodeError:
                        continue
                    if not isinstance(chunk, dict):
                        continue

                    if chunk.get("error"):
                        error = chunk["error"]
                        if isinstance(error, dict):
                            upstream_error = str(error.get("message") or error)
                        else:
                            upstream_error = str(error)
                        log_warn(f"[⚠️] Gemini sent an error inside the SSE stream: {upstream_error[:300]}")
                        break

                    feedback = chunk.get("promptFeedback") or {}
                    if isinstance(feedback, dict) and feedback.get("blockReason"):
                        upstream_error = f"Gemini blocked prompt: {feedback['blockReason']}"
                        log_warn(f"[⚠️] {upstream_error}")
                        break

                    candidates = chunk.get("candidates") or []
                    if chunk.get("usageMetadata"):
                        upstream_usage = chunk["usageMetadata"]
                    if not candidates:
                        if chunk.get("usageMetadata"):
                            seen_data = True
                        continue

                    cand = candidates[0]
                    seen_data = True
                    fr = cand.get("finishReason")
                    if fr:
                        upstream_finish = fr

                    content = cand.get("content") or {}
                    parts = content.get("parts") or []
                    for part in parts:
                        if not isinstance(part, dict):
                            continue
                        if "text" in part and part["text"]:
                            if not started:
                                yield self._message_start_event(msg_id, estimated_input_tokens)
                                started = True
                            text = part["text"]
                            if part.get("thought") is True:
                                if text_index is not None:
                                    yield SSEEvent(event="content_block_stop", data={
                                        "type": "content_block_stop", "index": text_index,
                                    })
                                    text_index = None
                                if thinking_index is None:
                                    thinking_index = next_block_index
                                    next_block_index += 1
                                    yield SSEEvent(event="content_block_start", data={
                                        "type": "content_block_start", "index": thinking_index,
                                        "content_block": {"type": "thinking", "thinking": ""},
                                    })
                                yield SSEEvent(event="content_block_delta", data={
                                    "type": "content_block_delta", "index": thinking_index,
                                    "delta": {"type": "thinking_delta", "thinking": text},
                                })
                            else:
                                if thinking_index is not None:
                                    yield SSEEvent(event="content_block_stop", data={
                                        "type": "content_block_stop", "index": thinking_index,
                                    })
                                    thinking_index = None
                                if text_index is None:
                                    text_index = next_block_index
                                    next_block_index += 1
                                    yield SSEEvent(event="content_block_start", data={
                                        "type": "content_block_start", "index": text_index,
                                        "content_block": {"type": "text", "text": ""},
                                    })
                                yield SSEEvent(event="content_block_delta", data={
                                    "type": "content_block_delta", "index": text_index,
                                    "delta": {"type": "text_delta", "text": text},
                                })
                        elif "functionCall" in part:
                            if not started:
                                yield self._message_start_event(msg_id, estimated_input_tokens)
                                started = True
                            if text_index is not None:
                                yield SSEEvent(event="content_block_stop", data={
                                    "type": "content_block_stop", "index": text_index,
                                })
                                text_index = None
                            if thinking_index is not None:
                                yield SSEEvent(event="content_block_stop", data={
                                    "type": "content_block_stop", "index": thinking_index,
                                })
                                thinking_index = None
                            fc = part["functionCall"] or {}
                            name = str(fc.get("name") or "")
                            raw_id = fc.get("id") or f"call_{uuid.uuid4().hex[:12]}"
                            tid = _ensure_toolu(str(raw_id))
                            sig_stream = (
                                fc.get("thought_signature")
                                or fc.get("thoughtSignature")
                                or part.get("thoughtSignature")
                                or part.get("thought_signature")
                                or ""
                            )
                            if sig_stream:
                                _cache_sig(str(raw_id), sig_stream)
                                _cache_sig(tid, sig_stream)
                            tb_index = next_block_index
                            next_block_index += 1
                            tool_block_indices.append(tb_index)
                            yield SSEEvent(event="content_block_start", data={
                                "type": "content_block_start", "index": tb_index,
                                "content_block": {"type": "tool_use", "id": tid, "name": name, "input": {}},
                            })
                            args_obj = fc.get("args", {})
                            if isinstance(args_obj, dict) and args_obj:
                                args_json = json.dumps(args_obj, ensure_ascii=False)
                                yield SSEEvent(event="content_block_delta", data={
                                    "type": "content_block_delta", "index": tb_index,
                                    "delta": {"type": "input_json_delta", "partial_json": args_json},
                                })
                            yield SSEEvent(event="content_block_stop", data={
                                "type": "content_block_stop", "index": tb_index,
                            })

                    if chunk.get("usageMetadata"):
                        upstream_usage = chunk["usageMetadata"]

        if upstream_error:
            raise RuntimeError(f"Upstream error: {upstream_error}")
        if not seen_data and upstream_finish is None:
            raise RuntimeError("Upstream closed the Gemini stream without sending any data")

        if not started:
            yield self._message_start_event(msg_id, estimated_input_tokens)
            started = True

        if text_index is not None:
            yield SSEEvent(event="content_block_stop", data={
                "type": "content_block_stop", "index": text_index,
            })
        if thinking_index is not None:
            yield SSEEvent(event="content_block_stop", data={
                "type": "content_block_stop", "index": thinking_index,
            })

        if not seen_data or upstream_finish is None:
            upstream_finish = "MAX_TOKENS"
            log_warn(f"[⚠️] Gemini stream no finishReason — treating as truncated for retry model={self.target_model}")

        has_tool = bool(tool_block_indices)
        mapped = self._map_finish_reason(upstream_finish, has_tool)
        if not mapped:
            mapped = "tool_use" if has_tool else "end_turn"
        if mapped == "max_tokens":
            log_warn(f"[⚠️] Gemini truncated MAX_TOKENS model={self.target_model}")

        in_tokens = int(upstream_usage.get("promptTokenCount", 0) or 0) if upstream_usage else 0
        if not in_tokens:
            in_tokens = estimated_input_tokens
        out_tokens = int(upstream_usage.get("candidatesTokenCount", 0) or 0) if upstream_usage else 0
        usage_delta: Dict[str, Any] = {"output_tokens": out_tokens, "input_tokens": in_tokens}
        if upstream_usage:
            cached = upstream_usage.get("cachedContentTokenCount")
            thoughts = upstream_usage.get("thoughtsTokenCount")
            if cached:
                usage_delta["cache_read_input_tokens"] = int(cached)
            if thoughts:
                usage_delta["reasoning_tokens"] = int(thoughts)
        yield SSEEvent(event="message_delta", data={
            "type": "message_delta",
            "delta": {"stop_reason": mapped, "stop_sequence": None},
            "usage": usage_delta,
        })
        yield SSEEvent(event="message_stop", data={"type": "message_stop"})
