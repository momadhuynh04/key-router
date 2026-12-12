import pytest

from config import image_limits
from config.model_map import ModelMapper
from models.anthropic import AnthropicRequest, Message
from proxy import image_context


def _image(n: int = 1) -> dict:
    return {
        "type": "image",
        "source": {"type": "base64", "media_type": "image/png", "data": f"data-{n}"},
    }


def _request(*contents, model="claude") -> AnthropicRequest:
    return AnthropicRequest(
        model=model,
        messages=[Message(role="user", content=list(content)) for content in contents],
    )


@pytest.fixture(autouse=True)
def isolated_limits(tmp_path, monkeypatch):
    config_path = tmp_path / "config.json"
    config_path.write_text("{}", encoding="utf-8")
    monkeypatch.setattr(image_limits, "_get_config_path", lambda: str(config_path))
    image_context.reset_stats()
    return config_path


def _images_in(request: AnthropicRequest) -> int:
    return image_context.count_images(request)


def test_prune_drops_oldest_and_keeps_recent():
    request = _request([_image(1), {"type": "text", "text": "a"}, _image(2)], [_image(3)])

    report = image_context.prune(request, {"enable": True, "max_images": 2, "keep_recent": 1, "placeholder": True})

    assert report["before"] == 3
    assert report["after"] == 2
    assert report["pruned"] == 1
    assert _images_in(request) == 2
    # the oldest image goes, the text stays, and the newest image is untouched
    assert request.messages[0].content[0]["type"] == "text"
    assert request.messages[0].content[1] == {"type": "text", "text": "a"}
    assert request.messages[1].content[0]["type"] == "image"


def test_noop_when_under_limit():
    request = _request([_image(1)], [_image(2)])
    report = image_context.prune(request, {"enable": True, "max_images": 5, "keep_recent": 1, "placeholder": True})

    assert report["pruned"] == 0
    assert _images_in(request) == 2


def test_disabled_leaves_history_untouched():
    request = _request([_image(1)], [_image(2)], [_image(3)])
    report = image_context.prune(request, {"enable": False, "max_images": 1, "keep_recent": 1, "placeholder": True})

    assert report["pruned"] == 0
    assert _images_in(request) == 3


def test_placeholders_keep_message_structure():
    request = _request([_image(1), _image(2), _image(3)])
    image_context.prune(request, {"enable": True, "max_images": 2, "keep_recent": 1, "placeholder": True})

    content = request.messages[0].content
    assert len(content) == 3
    assert content[0]["type"] == "text"
    assert "pruned" in content[0]["text"]
    assert content[1]["type"] == "image"
    assert content[2]["type"] == "image"


def test_placeholder_off_removes_the_block():
    request = _request([_image(1), _image(2)])
    image_context.prune(request, {"enable": True, "max_images": 1, "keep_recent": 1, "placeholder": False})

    content = request.messages[0].content
    assert len(content) == 1
    assert content[0]["type"] == "image"


def test_image_only_message_is_never_emptied():
    request = _request([_image(1)], [_image(2)])
    image_context.prune(request, {"enable": True, "max_images": 1, "keep_recent": 1, "placeholder": False})

    assert request.messages[0].content == [
        {"type": "text", "text": image_context.PLACEHOLDER.format(count=1, limit=1)}
    ]
    assert request.messages[1].content[0]["type"] == "image"


def test_prune_enforces_byte_budget():
    big = "x" * 600
    request = _request(
        [{"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": big + "1"}}],
        [{"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": big + "2"}}],
        [{"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": big + "3"}}],
    )
    report = image_context.prune(request, {
        "enable": True, "max_images": 100, "keep_recent": 1, "placeholder": True, "max_bytes": 1500,
    })

    assert report["pruned"] == 1
    assert report["bytes_before"] > 1500
    assert report["bytes_after"] <= 1500
    assert _images_in(request) == 2


def test_byte_budget_respects_keep_recent():
    big = "x" * 600
    request = _request(
        [{"type": "image", "source": {"type": "base64", "data": big + "1"}}],
        [{"type": "image", "source": {"type": "base64", "data": big + "2"}}],
    )
    report = image_context.prune(request, {
        "enable": True, "max_images": 100, "keep_recent": 1, "placeholder": True, "max_bytes": 100,
    })

    # Every candidate is older than the newest kept image; only the oldest may go.
    assert report["pruned"] == 1
    assert _images_in(request) == 1
    assert request.messages[1].content[0]["type"] == "image"


def test_protected_images_survive_pruning():
    protected = {**_image(1), "cache_control": {"type": "ephemeral"}}
    request = _request([protected, _image(2)], [_image(3)])

    image_context.prune(request, {"enable": True, "max_images": 2, "keep_recent": 1, "placeholder": True})

    types = [block.get("type") for block in request.messages[0].content]
    assert types == ["image", "text"]
    assert request.messages[0].content[0]["cache_control"]
    assert _images_in(request) == 2


def test_tool_result_images_are_pruned_and_pairing_survives():
    tool_turn = [
        {"type": "tool_use", "id": "toolu_1", "name": "screenshot", "input": {}},
        {"type": "tool_result", "tool_use_id": "toolu_1", "content": [_image(1), {"type": "text", "text": "ok"}]},
    ]
    request = _request(tool_turn, [_image(2)], [_image(3)])

    image_context.prune(request, {"enable": True, "max_images": 2, "keep_recent": 1, "placeholder": True})

    assert _images_in(request) == 2
    nested = request.messages[0].content[1]
    assert nested["type"] == "tool_result"
    assert nested["tool_use_id"] == "toolu_1"
    assert nested["content"][1] == {"type": "text", "text": "ok"}
    assert nested["content"][0]["type"] == "text"
    assert request.messages[0].content[0]["type"] == "tool_use"


def test_prune_is_deterministic_for_the_same_history():
    contents = [[_image(1), {"type": "text", "text": "x"}], [_image(2)], [_image(3)]]

    first = _request(*contents)
    second = _request(*contents)
    limits = {"enable": True, "max_images": 2, "keep_recent": 1, "placeholder": True}

    image_context.prune(first, limits)
    image_context.prune(second, limits)

    assert [m.content for m in first.messages] == [m.content for m in second.messages]


def test_stats_record_the_last_prune():
    request = _request([_image(1)], [_image(2)], model="claude-sonnet-4")
    image_context.prune(request, {"enable": True, "max_images": 1, "keep_recent": 1, "placeholder": True})

    snapshot = image_context.stats()
    assert snapshot["requests"] == 1
    assert snapshot["total_pruned"] == 1
    assert snapshot["last"]["before"] == 2
    assert snapshot["last"]["model"] == "claude-sonnet-4"
    assert snapshot["last"]["route"] == "claude"

def test_route_key_uses_mapping_key(monkeypatch):
    mapper = ModelMapper(config_path="/nonexistent/config.json")
    mapper.mappings = {
        "claude": "openrouter/anthropic/claude-sonnet-4.5",
        "codex": "openrouter/openai/gpt-5",
    }
    monkeypatch.setattr("proxy.image_context.model_mapper", mapper)

    assert image_context.route_key_for("claude-sonnet-4") == "claude"
    assert image_context.route_key_for("some-gpt-model") == "codex"
    assert image_context.route_key_for("unmapped-model") == "unmapped-model"


def test_route_key_uses_provider_for_direct_models(monkeypatch):
    monkeypatch.setattr("config.custom_providers.load_custom_providers", lambda: {"myprov": {}})

    assert image_context.route_key_for("deepseekplatform/deepseek-flash") == "deepseekplatform"
    assert image_context.route_key_for("myprov/some-model") == "myprov"


def test_per_route_override_applies():
    image_limits.set_limits({
        "enable": True,
        "max_images": 100,
        "keep_recent": 1,
        "placeholder": True,
        "routes": {"claude": {"max_images": 2, "keep_recent": 1}},
    })

    assert image_limits.limits_for("claude")["max_images"] == 2
    assert image_limits.limits_for("codex")["max_images"] == 100


def test_per_route_override_can_disable_pruning():
    image_limits.set_limits({"routes": {"codex": {"enable": False}}})

    assert image_limits.limits_for("codex")["enable"] is False
    assert image_limits.limits_for("claude")["enable"] is True


def test_prune_uses_the_per_route_override():
    image_limits.set_limits({"routes": {"claude": {"max_images": 2, "keep_recent": 1}}})
    request = _request([_image(1)], [_image(2)], [_image(3)], model="claude-sonnet-4")

    report = image_context.prune(request)

    assert report["route"] == "claude"
    assert report["limit"] == 2
    assert _images_in(request) == 2


def test_set_limits_validates_values():
    with pytest.raises(ValueError):
        image_limits.set_limits({"max_images": 0})
    with pytest.raises(ValueError):
        image_limits.set_limits({"max_images": 10_000})
    with pytest.raises(ValueError):
        image_limits.set_limits({"keep_recent": True})
    with pytest.raises(ValueError):
        image_limits.set_limits({"enable": "yes"})
    with pytest.raises(ValueError):
        image_limits.set_limits({"routes": {"claude": {"unknown": 1}}})


def test_limits_merge_keeps_other_config(isolated_limits):
    isolated_limits.write_text('{"model_mappings": {"claude": "openrouter/x"}}', encoding="utf-8")

    image_limits.set_limits({"max_images": 20})

    import json

    data = json.loads(isolated_limits.read_text(encoding="utf-8"))
    assert data["model_mappings"] == {"claude": "openrouter/x"}
    assert data["image_limits"]["max_images"] == 20


def test_untrusted_stored_values_are_coerced(isolated_limits):
    isolated_limits.write_text(
        '{"image_limits": {"enable": "x", "max_images": -5, "keep_recent": "abc", "routes": {"claude": {"max_images": 0}}}}',
        encoding="utf-8",
    )

    limits = image_limits.get_limits()
    assert limits["enable"] is image_limits.DEFAULTS["enable"]
    assert limits["max_images"] == 1
    assert limits["keep_recent"] == image_limits.DEFAULTS["keep_recent"]
    assert limits["routes"]["claude"]["max_images"] == 1
