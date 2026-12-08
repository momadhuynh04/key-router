import json

import pytest
from fastapi.testclient import TestClient

from config import codex_config
from config.custom_providers import invalidate_custom_providers_cache
from proxy import server_helpers
from proxy.app import create_app


@pytest.fixture
def claude_path(tmp_path):
    return tmp_path / "claude-settings.json"


@pytest.fixture
def no_ide_settings(monkeypatch):
    monkeypatch.setattr(server_helpers, "_remove_ide_login_override", lambda: [])


def test_uninstall_claude_code_removes_only_proxy_entries(claude_path, no_ide_settings, monkeypatch):
    monkeypatch.setattr(server_helpers, "claude_settings_path", lambda: str(claude_path))
    claude_path.write_text(json.dumps({
        "model": "sonnet",
        "env": {
            "ANTHROPIC_BASE_URL": "http://127.0.0.1:8082",
            "ANTHROPIC_API_KEY": "key-router",
            "KEEP_ME": "yes",
        },
    }), encoding="utf-8")

    result = server_helpers.uninstall_claude_code()

    assert result["changed"] is True
    assert sorted(result["removed"]) == ["ANTHROPIC_API_KEY", "ANTHROPIC_BASE_URL"]
    data = json.loads(claude_path.read_text(encoding="utf-8"))
    assert data["model"] == "sonnet"
    assert data["env"] == {"KEEP_ME": "yes"}


def test_uninstall_claude_code_keeps_user_credentials(claude_path, no_ide_settings):
    claude_path.write_text(json.dumps({
        "env": {"ANTHROPIC_BASE_URL": "https://api.anthropic.com", "ANTHROPIC_API_KEY": "sk-real"},
    }), encoding="utf-8")

    result = server_helpers.uninstall_claude_code(str(claude_path))

    assert result["changed"] is False
    data = json.loads(claude_path.read_text(encoding="utf-8"))
    assert data["env"]["ANTHROPIC_BASE_URL"] == "https://api.anthropic.com"


def test_uninstall_claude_code_drops_empty_env_block(claude_path, no_ide_settings, monkeypatch):
    monkeypatch.setattr(server_helpers, "claude_settings_path", lambda: str(claude_path))
    claude_path.write_text(json.dumps({
        "env": {"ANTHROPIC_BASE_URL": "http://127.0.0.1:8082/", "ANTHROPIC_API_KEY": "key-router"},
    }), encoding="utf-8")

    server_helpers.uninstall_claude_code()

    assert json.loads(claude_path.read_text(encoding="utf-8")) == {}


def test_claude_code_configured(claude_path, monkeypatch):
    monkeypatch.setattr(server_helpers, "claude_settings_path", lambda: str(claude_path))
    claude_path.write_text(json.dumps({"env": {"ANTHROPIC_BASE_URL": "http://127.0.0.1:8082"}}), encoding="utf-8")
    assert server_helpers.claude_code_configured() is True

    claude_path.write_text(json.dumps({"env": {"ANTHROPIC_BASE_URL": "https://api.anthropic.com"}}), encoding="utf-8")
    assert server_helpers.claude_code_configured() is False


def test_uninstall_codex_config_keeps_user_settings(tmp_path):
    path = tmp_path / "config.toml"
    path.write_text(
        'model = "gpt-5-codex"\n'
        'model_provider = "key-router"\n'
        '\n'
        '[model_providers.key-router]\n'
        'name = "key-router"\n'
        'base_url = "http://127.0.0.1:8082/v1"\n'
        'env_key = "KEY_ROUTER_API_KEY"\n'
        'wire_api = "responses"\n'
        '\n'
        '[model_providers.other]\n'
        'name = "other"\n'
        'base_url = "https://example.com/v1"\n',
        encoding="utf-8",
    )

    assert codex_config.codex_configured(str(path)) is True
    assert codex_config.uninstall_codex_config(str(path)) is True

    data = codex_config._read_toml(str(path))
    assert data == {"model": "gpt-5-codex", "model_providers": {"other": {"name": "other", "base_url": "https://example.com/v1"}}}
    assert codex_config.codex_configured(str(path)) is False


def test_uninstall_codex_config_noop_when_not_configured(tmp_path):
    path = tmp_path / "config.toml"
    path.write_text('model = "gpt-5-codex"\n', encoding="utf-8")

    assert codex_config.uninstall_codex_config(str(path)) is False
    assert codex_config._read_toml(str(path)) == {"model": "gpt-5-codex"}


def test_remove_codex_env_var_deletes_our_environment_file(tmp_path, monkeypatch):
    monkeypatch.setattr(codex_config.platform, "system", lambda: "Linux")
    monkeypatch.setattr(codex_config.subprocess, "run", lambda *args, **kwargs: None)
    env_dir = tmp_path / ".config" / "environment.d"
    env_dir.mkdir(parents=True)
    conf = env_dir / "key-router.conf"
    conf.write_text("KEY_ROUTER_API_KEY=key-router\n", encoding="utf-8")

    codex_config.remove_codex_env_var(home=str(tmp_path))

    assert not conf.exists()


@pytest.fixture
def client(tmp_path, monkeypatch):
    config_path = tmp_path / "config.json"
    config_path.write_text("{}", encoding="utf-8")
    monkeypatch.setattr("config.custom_providers._get_config_path", lambda: str(config_path))
    monkeypatch.setattr("config.secrets._get_secrets_path", lambda: str(tmp_path / "secrets.json"))
    monkeypatch.setattr("config.runtime_settings._get_config_path", lambda: str(config_path))
    invalidate_custom_providers_cache()
    yield TestClient(create_app())
    invalidate_custom_providers_cache()


def test_settings_reports_and_removes_integrations(client, tmp_path, monkeypatch):
    claude_path = tmp_path / "claude-settings.json"
    codex_path = tmp_path / "codex-config.toml"
    monkeypatch.setattr(server_helpers, "claude_settings_path", lambda: str(claude_path))
    monkeypatch.setattr(server_helpers, "_remove_ide_login_override", lambda: [])
    monkeypatch.setattr(codex_config, "get_codex_config_path", lambda: str(codex_path))
    monkeypatch.setattr("proxy.routers.settings.remove_codex_env_var", lambda home=None: [])

    claude_path.write_text(json.dumps({"env": {"ANTHROPIC_BASE_URL": "http://127.0.0.1:8082"}}), encoding="utf-8")
    codex_path.write_text('model_provider = "key-router"\n[model_providers.key-router]\nbase_url = "http://127.0.0.1:8082/v1"\n', encoding="utf-8")

    data = client.get("/api/settings").json()
    assert data["integrations"] == {"claude_code": {"configured": True}, "codex": {"configured": True}}

    response = client.delete("/api/settings/integrations/claude-code")

    assert response.status_code == 200
    assert response.json()["integrations"] == {"claude_code": {"configured": False}, "codex": {"configured": True}}

    response = client.delete("/api/settings/integrations/codex")

    assert response.status_code == 200
    assert response.json()["integrations"] == {"claude_code": {"configured": False}, "codex": {"configured": False}}
    assert client.delete("/api/settings/integrations/nope").status_code == 404
