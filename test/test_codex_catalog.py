import json
import os
import tomllib

import pytest

from config import codex_config
from config.codex_models import (
    FALLBACK_INSTRUCTIONS,
    build_model_catalog,
    get_codex_catalog_path,
    route_display_name,
    write_model_catalog,
)


TARGET = "commandcode/deepseek/deepseek-v4.1-flash"


@pytest.fixture
def mappings(monkeypatch):
    data = {
        "codex": TARGET,
        "claude": TARGET,
    }
    client = {"default_model": TARGET, "selected": [TARGET]}
    monkeypatch.setattr(codex_config, "_current_mappings", lambda: dict(data))
    monkeypatch.setattr(codex_config, "_current_client_config", lambda: dict(client))
    return data


def _write_cache(path, models):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"models": models}), encoding="utf-8")


def _cache_model(slug="gpt-6-luna", visibility="list", instructions="You are Codex."):
    return {
        "slug": slug,
        "display_name": "GPT-6-Luna",
        "description": "Cached model",
        "visibility": visibility,
        "priority": 1,
        "shell_type": "unified_exec",
        "tool_mode": "code_mode_only",
        "model_messages": {"instructions_template": instructions},
        "upgrade": {"model": "next", "migration_markdown": "upgrade"},
        "service_tiers": [{"id": "priority", "name": "Fast", "description": "fast"}],
        "additional_speed_tiers": ["fast"],
    }


def test_route_display_name_formats_provider_and_model():
    assert (
        route_display_name("commandcode/deepseek/deepseek-v4.1-flash")
        == "deepseek-v4.1-flash (kr-commandcode)"
    )
    assert (
        route_display_name("openrouter/anthropic/claude-sonnet-4.5")
        == "claude-sonnet-4.5 (kr-openrouter)"
    )
    assert route_display_name("nvidia-nim/meta/llama-3") == "llama-3 (kr-nvidia-nim)"
    assert route_display_name("plain-model") == "plain-model"


def test_catalog_uses_codex_route_and_dedupes_claude(tmp_path):
    cache_path = tmp_path / "missing-cache.json"
    catalog = build_model_catalog(
        mappings={
            "codex": "commandcode/deepseek/deepseek-v4.1-flash",
            "claude": "commandcode/deepseek/deepseek-v4.1-flash",
        },
        cache_path=str(cache_path),
    )

    assert len(catalog["models"]) == 1
    model = catalog["models"][0]
    assert model["slug"] == "codex"
    assert model["display_name"] == "deepseek-v4.1-flash (kr-commandcode)"
    assert model["description"] == (
        "key-router route 'codex' -> commandcode/deepseek/deepseek-v4.1-flash"
    )
    assert model["visibility"] == "list"
    assert model["supported_in_api"] is True
    assert model["priority"] == 0
    assert model["tool_mode"] is None
    assert model["use_responses_lite"] is False
    assert model["prefer_websockets"] is False
    assert model["apply_patch_tool_type"] == "freeform"
    assert model["model_messages"]["instructions_template"] == FALLBACK_INSTRUCTIONS


def test_catalog_keeps_existing_configured_model_slug(tmp_path):
    catalog = build_model_catalog(
        mappings={
            "codex": "commandcode/deepseek/deepseek-v4.1-flash",
            "claude": "commandcode/deepseek/deepseek-v4.1-flash",
        },
        model_slug="gpt-6.3-astra",
        cache_path=str(tmp_path / "missing.json"),
    )

    model = catalog["models"][0]
    assert model["slug"] == "gpt-6.3-astra"
    assert model["display_name"] == "deepseek-v4.1-flash (kr-commandcode)"


def test_catalog_lists_distinct_routes_after_codex(tmp_path):
    catalog = build_model_catalog(
        mappings={
            "claude": "openrouter/anthropic/claude-sonnet-4.5",
            "gpt-5.4": "openrouter/openai/gpt-5.4",
            "codex": "commandcode/deepseek/deepseek-v4.1-flash",
        },
        model_slug="gpt-5.4",
        cache_path=str(tmp_path / "missing.json"),
    )

    models = catalog["models"]
    assert [m["slug"] for m in models] == ["gpt-5.4", "codex"]
    assert models[0]["display_name"] == "gpt-5.4 (kr-openrouter)"
    assert models[1]["display_name"] == "deepseek-v4.1-flash (kr-commandcode)"
    assert [m["priority"] for m in models] == [0, 1]


def test_catalog_clones_given_codex_cache_entry(tmp_path):
    cache_path = tmp_path / "models_cache.json"
    _write_cache(cache_path, [
        _cache_model("hidden", visibility="hide", instructions="hidden"),
        _cache_model("gpt-6-luna", instructions="Cached Codex instructions"),
    ])

    catalog = build_model_catalog(
        mappings={"codex": "commandcode/deepseek/deepseek-v4.1-flash"},
        cache_path=str(cache_path),
        context_window=64000,
    )

    model = catalog["models"][0]
    assert model["slug"] == "codex"
    assert model["display_name"] == "deepseek-v4.1-flash (kr-commandcode)"
    assert model["model_messages"]["instructions_template"] == "Cached Codex instructions"
    assert model["tool_mode"] is None
    assert model["use_responses_lite"] is False
    assert model["prefer_websockets"] is False
    assert model["supports_search_tool"] is False
    assert model["shell_type"] == "unified_exec"
    assert model["upgrade"] is None
    assert model["service_tiers"] == []
    assert model["additional_speed_tiers"] == []
    assert model["context_window"] == 64000
    assert model["max_context_window"] >= 64000


def test_catalog_without_routes_is_still_valid(tmp_path):
    catalog = build_model_catalog(mappings={}, cache_path=str(tmp_path / "missing.json"))
    model = catalog["models"][0]
    assert model["slug"] == "codex"
    assert model["display_name"] == "key-router (no route)"
    assert model["model_messages"]["instructions_template"]


def test_setup_writes_catalog_and_points_config_at_it(tmp_path, mappings):
    path = tmp_path / ".codex" / "config.toml"
    changed = codex_config.setup_codex_config(
        config_path=str(path), context_window=128000
    )

    assert changed is True
    data = tomllib.loads(path.read_text(encoding="utf-8"))
    catalog_path = get_codex_catalog_path(str(path))
    assert data["model_catalog_json"] == catalog_path
    assert data["model_context_window"] == 128000
    assert data["model"] == TARGET

    catalog = json.loads(open(catalog_path, encoding="utf-8").read())
    model = catalog["models"][0]
    assert model["slug"] == TARGET
    assert model["display_name"] == "deepseek-v4.1-flash (kr-commandcode)"
    assert model["description"] == f"key-router model '{TARGET}'"
    assert model["context_window"] == 128000
    assert model["model_messages"]["instructions_template"]


def test_setup_is_idempotent_with_catalog(tmp_path, mappings):
    path = tmp_path / "config.toml"
    assert codex_config.setup_codex_config(config_path=str(path)) is True
    mtime = os.path.getmtime(path)

    assert codex_config.setup_codex_config(config_path=str(path)) is False
    assert os.path.getmtime(path) == mtime


def test_sync_catalog_follows_exposed_model_changes(tmp_path, monkeypatch):
    path = tmp_path / "config.toml"
    current = {"default_model": TARGET, "selected": [TARGET]}
    monkeypatch.setattr(codex_config, "_current_client_config", lambda: dict(current))
    codex_config.setup_codex_config(config_path=str(path))

    new_target = "openrouter/anthropic/claude-sonnet-4.5"
    current["default_model"] = new_target
    current["selected"] = [new_target]
    assert codex_config.sync_codex_model_catalog(config_path=str(path)) is True

    catalog = json.loads(
        open(get_codex_catalog_path(str(path)), encoding="utf-8").read()
    )
    model = catalog["models"][0]
    assert model["slug"] == new_target
    assert model["display_name"] == "claude-sonnet-4.5 (kr-openrouter)"
    assert model["description"] == f"key-router model '{new_target}'"
    data = tomllib.loads(path.read_text(encoding="utf-8"))
    assert data["model"] == new_target


def test_context_window_sync_updates_catalog(tmp_path, mappings):
    path = tmp_path / "config.toml"
    codex_config.setup_codex_config(config_path=str(path), context_window=128000)

    codex_config.sync_codex_context_window(64000, config_path=str(path))
    catalog = json.loads(
        open(get_codex_catalog_path(str(path)), encoding="utf-8").read()
    )
    assert catalog["models"][0]["context_window"] == 64000

    codex_config.sync_codex_context_window(None, config_path=str(path), clear=True)
    catalog = json.loads(
        open(get_codex_catalog_path(str(path)), encoding="utf-8").read()
    )
    assert catalog["models"][0]["context_window"] != 64000


def test_uninstall_removes_managed_catalog(tmp_path, mappings):
    path = tmp_path / "config.toml"
    path.write_text('model = "gpt-5-codex"\n', encoding="utf-8")
    codex_config.setup_codex_config(config_path=str(path))
    catalog_path = get_codex_catalog_path(str(path))
    assert os.path.exists(catalog_path)

    assert codex_config.uninstall_codex_config(str(path)) is True

    data = tomllib.loads(path.read_text(encoding="utf-8"))
    assert data == {"model": "gpt-5-codex"}
    assert not os.path.exists(catalog_path)


def test_uninstall_keeps_users_own_catalog(tmp_path):
    path = tmp_path / "config.toml"
    other_catalog = tmp_path / "user-models.json"
    other_catalog.write_text('{"models": []}', encoding="utf-8")
    path.write_text(
        'model_provider = "key-router"\n'
        f'model_catalog_json = {json.dumps(str(other_catalog))}\n'
        '\n'
        '[model_providers.key-router]\n'
        'name = "key-router"\n'
        'base_url = "http://127.0.0.1:8082/v1"\n'
        'env_key = "KEY_ROUTER_API_KEY"\n'
        'wire_api = "responses"\n',
        encoding="utf-8",
    )

    codex_config.uninstall_codex_config(str(path))

    data = tomllib.loads(path.read_text(encoding="utf-8"))
    assert data["model_catalog_json"] == str(other_catalog)
    assert other_catalog.exists()


def test_write_model_catalog_is_atomic_and_idempotent(tmp_path):
    path = tmp_path / "sub" / "catalog.json"
    catalog = {"models": [{"slug": "codex"}]}

    assert write_model_catalog(str(path), catalog) is True
    assert write_model_catalog(str(path), catalog) is False
    assert json.loads(path.read_text(encoding="utf-8")) == catalog
