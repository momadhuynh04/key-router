import json
import time
import uuid
from dataclasses import dataclass
from typing import Any, Dict, Optional

import httpx
from fastapi.responses import JSONResponse

_STRICT_CONTEXT_ERROR_MARKERS = (
    "context_length_exceeded",
    "maximum context length",
    "exceeds the model's maximum context",
    "context length exceeded",
    "prompt is too long",
    "exceed context limit",
    "input token count exceeds",
    "too many tokens",
)

_SOFT_CONTEXT_ERROR_MARKERS = (
    "context window",
    "maximum number of tokens",
)

_MAX_TOKENS_PARAM_MARKERS = (
    "max_tokens",
    "max_output_tokens",
    "max_completion_tokens",
    "maxoutputtokens",
)


def is_context_length_error(text: Any) -> bool:
    if not isinstance(text, str):
        text = str(text or "")
    lowered = text.lower()
    if any(marker in lowered for marker in _STRICT_CONTEXT_ERROR_MARKERS):
        return True
    if any(marker in lowered for marker in _SOFT_CONTEXT_ERROR_MARKERS):
        # Avoid mistaking an invalid `max_tokens` parameter error for prompt overflow
        if any(p in lowered for p in _MAX_TOKENS_PARAM_MARKERS) and "input" not in lowered and "prompt" not in lowered:
            return False
        return True
    return False


@dataclass
class ErrorInfo:
    status: int = 500
    message: str = ""
    code: Optional[str] = None
    error_type: Optional[str] = None
    param: Optional[str] = None


def parse_error_payload(payload: Any, status: int = 400) -> ErrorInfo:
    # Gemini streaming errors sometimes arrive wrapped in a 1-element list: [{"error": {...}}]
    if isinstance(payload, list) and payload and isinstance(payload[0], dict):
        payload = payload[0]
    message = ""
    code = error_type = param = None
    if isinstance(payload, dict):
        inner = payload.get("error")
        if isinstance(inner, dict):
            message = inner.get("message") or ""
            raw_code = inner.get("code")
            if isinstance(raw_code, str):
                code = raw_code
            elif isinstance(raw_code, int) and 400 <= raw_code < 600 and status == 500:
                status = raw_code
            if isinstance(inner.get("status"), str) and not error_type:
                error_type = inner["status"]
            if isinstance(inner.get("type"), str):
                error_type = inner["type"]
            if isinstance(inner.get("param"), str):
                param = inner["param"]
            metadata = inner.get("metadata")
            if isinstance(metadata, dict):
                detail = ""
                raw = metadata.get("raw")
                if isinstance(raw, str) and raw.strip():
                    try:
                        raw_error = (json.loads(raw) or {}).get("error")
                        if isinstance(raw_error, dict):
                            detail = str(raw_error.get("message") or "")
                        elif raw_error:
                            detail = str(raw_error)
                    except (json.JSONDecodeError, TypeError, AttributeError):
                        detail = raw.strip()
                if detail:
                    provider_name = str(metadata.get("provider_name") or "").strip()
                    message = (
                        f"{message} ({provider_name}: {detail})"
                        if provider_name else f"{message} ({detail})"
                    )
        elif isinstance(inner, str):
            message = inner
        else:
            if isinstance(payload.get("message"), str):
                message = payload["message"]
            if isinstance(payload.get("type"), str) and payload["type"] != "error":
                error_type = payload["type"]
            if isinstance(payload.get("code"), str):
                code = payload["code"]
            if isinstance(payload.get("param"), str):
                param = payload["param"]
    combined = " ".join(part for part in (message, code or "", error_type or "") if part)
    if is_context_length_error(combined):
        code = "context_length_exceeded"
        error_type = "invalid_request_error"
        status = 400
    return ErrorInfo(
        status=status,
        message=message,
        code=code,
        error_type=error_type,
        param=param,
    )


def parse_error_text(text: str, status: int = 400) -> ErrorInfo:
    raw = text or ""
    try:
        payload = json.loads(raw)
    except (json.JSONDecodeError, TypeError):
        payload = None
    if payload is not None:
        info = parse_error_payload(payload, status=status)
        if info.message:
            return info
    info = ErrorInfo(status=status, message=raw[:2000])
    if is_context_length_error(raw):
        info.status = 400
        info.code = "context_length_exceeded"
        info.error_type = "invalid_request_error"
    return info


def upstream_error_text(exc: Exception) -> str:
    if isinstance(exc, httpx.HTTPStatusError) and exc.response is not None:
        try:
            return exc.response.text or ""
        except Exception:
            return ""
    return str(exc) or exc.__class__.__name__


def extract_upstream_error(exc: Exception) -> ErrorInfo:
    """Normalize any provider exception into a Codex/OpenAI-compatible error."""
    if isinstance(exc, httpx.HTTPStatusError):
        status = exc.response.status_code if exc.response is not None else 500
        raw = upstream_error_text(exc)
        info = parse_error_text(raw, status=status)
        if not info.message:
            info.message = raw[:2000] or str(exc)
        return info
    message = str(exc) or exc.__class__.__name__
    stripped = (
        message[len("Upstream error: "):]
        if message.startswith("Upstream error: ")
        else message
    )
    info = parse_error_text(stripped, status=500)
    if not info.message:
        info.message = message
    if info.code == "context_length_exceeded":
        info.status = 400
        info.error_type = info.error_type or "invalid_request_error"
    return info


def _sanitize(msg: str, limit: int = 2000) -> str:
    if not isinstance(msg, str):
        msg = str(msg)
    return msg[:limit]


def anthropic_error(
    status_code: int,
    message: str,
    error_type: Optional[str] = None,
) -> JSONResponse:
    if error_type:
        resolved = error_type
    elif status_code == 429:
        resolved = "rate_limit_error"
    elif status_code == 529:
        resolved = "overloaded_error"
    elif status_code == 400:
        resolved = "invalid_request_error"
    elif status_code == 401:
        resolved = "authentication_error"
    elif status_code == 403:
        resolved = "permission_error"
    elif status_code == 404:
        resolved = "not_found_error"
    else:
        resolved = "api_error"
    return JSONResponse(
        status_code=status_code,
        content={"type": "error", "error": {"type": resolved, "message": _sanitize(message)}},
    )


def openai_error(
    status_code: int,
    message: str,
    *,
    code: Optional[str] = None,
    error_type: Optional[str] = None,
    param: Optional[str] = None,
) -> JSONResponse:
    error: Dict[str, Any] = {
        "message": _sanitize(message),
        "type": error_type or ("invalid_request_error" if status_code == 400 else "api_error"),
        "code": code,
    }
    if param is not None:
        error["param"] = param
    return JSONResponse(status_code=status_code, content={"error": error})


def responses_failed_payload(
    response: Optional[Dict[str, Any]],
    info: ErrorInfo,
    sequence_number: Optional[int] = None,
) -> Dict[str, Any]:
    code = info.code
    if not code:
        code = "context_length_exceeded" if is_context_length_error(info.message) else "server_error"
    error: Dict[str, Any] = {"code": code, "message": _sanitize(info.message)}
    if info.error_type:
        error["type"] = info.error_type
    if info.param:
        error["param"] = info.param
    base = dict(response or {})
    base.setdefault("id", f"resp_{uuid.uuid4().hex[:24]}")
    base.setdefault("object", "response")
    base.setdefault("created_at", int(time.time()))
    base["status"] = "failed"
    base.setdefault("output", [])
    base.setdefault("usage", None)
    base["error"] = error
    event: Dict[str, Any] = {"type": "response.failed", "response": base}
    if sequence_number is not None:
        event["sequence_number"] = sequence_number
    return event


def responses_failed_sse(
    response: Optional[Dict[str, Any]],
    info: ErrorInfo,
    sequence_number: Optional[int] = None,
) -> str:
    return (
        "event: response.failed\ndata: "
        + json.dumps(responses_failed_payload(response, info, sequence_number))
        + "\n\n"
    )


def response_failed_sse(message: str) -> str:
    context = is_context_length_error(message)
    info = ErrorInfo(
        status=400 if context else 500,
        message=message,
        code="context_length_exceeded" if context else "api_error",
        error_type="invalid_request_error" if context else None,
    )
    return responses_failed_sse(None, info)
