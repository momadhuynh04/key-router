import asyncio
from typing import Any, Dict, List

import pytest
from fastapi.testclient import TestClient

from config import image_limits
from config.custom_providers import invalidate_custom_providers_cache
from models.anthropic import AnthropicResponse, AnthropicUsage
from models.events import SSEEvent
from proxy import image_context
from proxy.app import create_app
from proxy.retry import AGENTIC_RETRY_ATTEMPTS


def _image(index: int) -> Dict[str, Any]:
    return {
        "type": "image",
        "source": {"type": "base64", "media_type": "image/png", "data": f"img-{index}"},
    }


def _messages(count: int) -> List[Dict[str, Any]]:
    history = []
    for index in range(count):
        history.append({"role": "user", "content": [{"type": "text", "text": f"turn {index}"}, _image(index)]})
        history.append({"role": "assistant", "content": [{"type": "text", "text": f"ok {index}"}]})
    return history


class RecordingProvider:
    """Captures the body the ingress translated, so the image count is visible."""

    def __init__(self):
        self.bodies: List[Dict[str, Any]] = []
        self.target_model = "recorded"

    async def translate_request(self, anthropic_request):
        body = anthropic_request.model_dump(exclude_none=True)
        self.bodies.append(body)
        return body

    async def stream(self, request_body):
        yield SSEEvent(event="message_stop", data={"type": "message_stop"})

    async def generate(self, request_body):
        return AnthropicResponse(
            id="msg_1",
            model=request_body.get("model", "recorded"),
            content=[{"type": "text", "text": "done"}],
            role="assistant",
            stop_reason="end_turn",
            usage=AnthropicUsage(input_tokens=1, output_tokens=1),
        )


def _images_in(body: Dict[str, Any]) -> int:
    total = 0
    for message in body.get("messages") or []:
        content = message.get("content")
        if not isinstance(content, list):
            continue
        for block in content:
            if block.get("type") == "image":
                total += 1
            elif block.get("type") == "tool_result" and isinstance(block.get("content"), list):
                total += sum(1 for part in block["content"] if part.get("type") == "image")
    return total


@pytest.fixture
def env(tmp_path, monkeypatch):
    config_path = tmp_path / "config.json"
    config_path.write_text("{}", encoding="utf-8")
    monkeypatch.setattr(image_limits, "_get_config_path", lambda: str(config_path))
    monkeypatch.setattr("config.custom_providers._get_config_path", lambda: str(config_path))
    monkeypatch.setattr("config.secrets._get_secrets_path", lambda: str(tmp_path / "secrets.json"))
    monkeypatch.setattr("config.runtime_settings._get_config_path", lambda: str(config_path))
    invalidate_custom_providers_cache()
    image_context.reset_stats()
    yield config_path
    invalidate_custom_providers_cache()


@pytest.fixture
def provider(monkeypatch):
    recording = RecordingProvider()
    monkeypatch.setattr("proxy.routers.anthropic.provider_router.get_provider_for_anthropic", lambda model: recording)
    monkeypatch.setattr("proxy.routers.openai.provider_router.get_provider_for_openai", lambda model: recording)
    monkeypatch.setattr("proxy.routers.responses.provider_router.get_provider_for_openai", lambda model: recording)
    return recording


@pytest.fixture
def client(env):
    return TestClient(create_app())


def test_anthropic_ingress_prunes_old_images(client, provider):
    image_limits.set_limits({"max_images": 2, "keep_recent": 1})

    response = client.post(
        "/v1/messages",
        json={"model": "claude-sonnet-4", "max_tokens": 64, "messages": _messages(4)},
    )

    assert response.status_code == 200
    assert provider.bodies, "translate_request was not called"
    assert _images_in(provider.bodies[0]) == 2
    assert image_context.stats()["total_pruned"] == 2


def test_anthropic_ingress_stream_prunes(client, provider):
    image_limits.set_limits({"max_images": 2, "keep_recent": 1})

    with client.stream(
        "POST",
        "/v1/messages",
        json={"model": "claude-sonnet-4", "max_tokens": 64, "stream": True, "messages": _messages(4)},
    ) as response:
        list(response.iter_lines())

    assert provider.bodies
    assert _images_in(provider.bodies[0]) == 2


def test_openai_ingress_prunes_old_images(client, provider):
    image_limits.set_limits({"max_images": 2, "keep_recent": 1})
    history = []
    for index in range(4):
        history.append({
            "role": "user",
            "content": [
                {"type": "text", "text": f"turn {index}"},
                {"type": "image_url", "image_url": {"url": f"data:image/png;base64,img-{index}"}},
            ],
        })
        history.append({"role": "assistant", "content": f"ok {index}"})

    response = client.post("/v1/chat/completions", json={"model": "claude-sonnet-4", "messages": history})

    assert response.status_code == 200
    assert provider.bodies
    assert _images_in(provider.bodies[0]) == 2


def test_responses_ingress_prunes_old_images(client, provider):
    image_limits.set_limits({"max_images": 2, "keep_recent": 1})
    history = []
    for index in range(4):
        history.append({
            "role": "user",
            "content": [
                {"type": "input_text", "text": f"turn {index}"},
                {"type": "input_image", "image_url": f"data:image/png;base64,img-{index}"},
            ],
        })
        history.append({"role": "assistant", "content": [{"type": "output_text", "text": f"ok {index}"}]})

    response = client.post(
        "/v1/responses",
        json={"model": "claude-sonnet-4", "input": history, "max_output_tokens": 64},
    )

    assert response.status_code == 200
    assert provider.bodies
    assert _images_in(provider.bodies[0]) == 2


def test_disabled_pruning_leaves_the_request_untouched(client, provider):
    image_limits.set_limits({"enable": False, "max_images": 1})

    client.post(
        "/v1/messages",
        json={"model": "claude-sonnet-4", "max_tokens": 64, "messages": _messages(3)},
    )

    assert _images_in(provider.bodies[0]) == 3
    assert image_context.stats()["total_pruned"] == 0


def test_pruning_preserves_tool_pairing(client, provider):
    image_limits.set_limits({"max_images": 1, "keep_recent": 1})
    history = [
        {
            "role": "assistant",
            "content": [{"type": "tool_use", "id": "toolu_1", "name": "shot", "input": {}}],
        },
        {
            "role": "user",
            "content": [
                {
                    "type": "tool_result",
                    "tool_use_id": "toolu_1",
                    "content": [_image(0), {"type": "text", "text": "captured"}],
                },
                {"type": "text", "text": "next"},
            ],
        },
        {"role": "assistant", "content": [{"type": "text", "text": "ok"}]},
        {"role": "user", "content": [_image(1)]},
    ]

    response = client.post(
        "/v1/messages",
        json={"model": "claude-sonnet-4", "max_tokens": 64, "messages": history},
    )

    assert response.status_code == 200
    body = provider.bodies[0]
    assert _images_in(body) == 1
    tool_result = next(
        block
        for message in body["messages"]
        if isinstance(message.get("content"), list)
        for block in message["content"]
        if block.get("type") == "tool_result"
    )
    assert tool_result["tool_use_id"] == "toolu_1"


def test_settings_api_returns_and_updates_image_limits(client):
    data = client.get("/api/settings").json()
    assert data["image_limits"]["max_images"] == image_limits.DEFAULTS["max_images"]

    response = client.put(
        "/api/settings/image-limits",
        json={"enable": True, "max_images": 12, "keep_recent": 2, "placeholder": False, "routes": {}},
    )

    assert response.status_code == 200
    assert response.json()["image_limits"]["max_images"] == 12
    assert client.get("/api/settings").json()["image_limits"]["keep_recent"] == 2


def test_settings_api_rejects_bad_limits(client):
    response = client.put(
        "/api/settings/image-limits",
        json={"enable": True, "max_images": 0, "keep_recent": 1, "placeholder": True, "routes": {}},
    )

    assert response.status_code == 400
