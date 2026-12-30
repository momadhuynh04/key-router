import json

import pytest

from config import client_models
from proxy import server_helpers


TARGET = "commandcode/deepseek/deepseek-v4.1-flash"
OTHER = "openrouter/anthropic/claude-sonnet-4.5"
LABEL = "deepseek-v4.1-flash (kr-commandcode)"


@pytest.fixture
def claude_env(tmp_path, monkeypatch):
    settings_path = tmp_path / "claude-settings.json"
    config_path = tmp_path / "config.json"
    config_path.write_text(json.dumps({
        "model_mappings": {"claude": TARGET, "codex": TARGET},
        "client_models": {
            "claude": {"default_model": TARGET, "selected": [TARGET, OTHER]},
            "codex": {"default_model": TARGET, "selected": [TARGET]},
        },
    }), encoding="utf-8")
    monkeypatch.setattr(server_helpers, "claude_settings_path", lambda: str(settings_path))
    monkeypatch.setattr(client_models, "_get_config_path", lambda: str(config_path))
    return settings_path, config_path


def _read(path):
    return json.loads(path.read_text(encoding="utf-8"))


def test_claude_behaves_as_follows_selected_family():
    assert server_helpers._claude_behaves_as("fable") == "claude-fable-5-1"
    assert server_helpers._claude_behaves_as("sonnet") == "claude-sonnet-4-6"
    assert server_helpers._claude_behaves_as("claude-opus-5") == "claude-opus-4-8"
    assert server_helpers._claude_behaves_as("haiku") == "claude-haiku-4-5"
    assert server_helpers._claude_behaves_as(None) == "claude-sonnet-4-6"


def test_setup_claude_env_exposes_models_and_preserves_user_settings(claude_env):
    settings_path, _ = claude_env
    settings_path.write_text(json.dumps({
        "model": "fable",
        "permissions": {"defaultMode": "auto"},
        "env": {"KEEP_ME": "yes", "ANTHROPIC_MODEL": "kr-claude"},
    }), encoding="utf-8")

    assert server_helpers.setup_claude_code() is True
    data = _read(settings_path)

    assert data["model"] == TARGET
    assert data["permissions"] == {"defaultMode": "auto"}
    assert data["env"]["KEEP_ME"] == "yes"
    assert data["env"]["ANTHROPIC_BASE_URL"] == server_helpers.PROXY_URL
    assert data["env"]["ANTHROPIC_API_KEY"] == "key-router"
    assert "ANTHROPIC_MODEL" not in data["env"]
    picker = data["modelPicker"]
    assert picker["replaceBuiltInOptions"] is True
    assert [row["model"] for row in picker["options"]] == [TARGET, OTHER]
    assert picker["options"][0] == {
        "model": TARGET,
        "label": LABEL,
        "description": f"key-router model '{TARGET}'",
        "behavesAs": "claude-sonnet-4-6",
    }
    assert picker["options"][1]["label"] == "claude-sonnet-4.5 (kr-openrouter)"
    assert picker["options"][1]["behavesAs"] == "claude-sonnet-4-6"

    assert server_helpers.setup_claude_code() is False


def test_setup_claude_env_keeps_user_rows_and_current_exposed_model(claude_env):
    settings_path, _ = claude_env
    settings_path.write_text(json.dumps({
        "model": OTHER,
        "modelPicker": {
            "options": [{"model": "my-model", "label": "Mine"}],
            "replaceBuiltInOptions": False,
        },
    }), encoding="utf-8")

    server_helpers.setup_claude_code()
    data = _read(settings_path)

    assert data["model"] == OTHER
    picker = data["modelPicker"]
    assert picker["replaceBuiltInOptions"] is False
    assert [row["model"] for row in picker["options"]] == ["my-model", TARGET, OTHER]
    assert picker["options"][1]["behavesAs"] == "claude-sonnet-4-6"


def test_sync_claude_model_display_updates_exposed_rows(claude_env):
    settings_path, config_path = claude_env
    settings_path.write_text(json.dumps({
        "env": {
            "ANTHROPIC_BASE_URL": server_helpers.PROXY_URL,
            "ANTHROPIC_API_KEY": "key-router",
        },
        "model": OTHER,
    }), encoding="utf-8")

    assert server_helpers.sync_claude_model_display() is True
    data = _read(settings_path)
    assert data["model"] == OTHER
    assert [row["model"] for row in data["modelPicker"]["options"]] == [TARGET, OTHER]

    config_path.write_text(json.dumps({
        "model_mappings": {"claude": TARGET},
        "client_models": {
            "claude": {
                "default_model": TARGET,
                "selected": [TARGET, "openrouter/anthropic/claude-opus-4.8"],
            },
        },
    }), encoding="utf-8")
    assert server_helpers.sync_claude_model_display(force_default=True) is True
    data = _read(settings_path)
    assert data["model"] == TARGET
    rows = data["modelPicker"]["options"]
    assert [row["model"] for row in rows] == [TARGET, "openrouter/anthropic/claude-opus-4.8"]
    assert rows[1]["label"] == "claude-opus-4.8 (kr-openrouter)"
    assert rows[1]["behavesAs"] == "claude-opus-4-8"


def test_sync_claude_model_display_ignores_unconfigured_settings(claude_env, tmp_path):
    _, _ = claude_env
    path = tmp_path / "other.json"
    path.write_text(json.dumps({
        "env": {"ANTHROPIC_BASE_URL": "https://api.anthropic.com"},
        "model": "fable",
    }), encoding="utf-8")
    assert server_helpers.sync_claude_model_display(str(path)) is False
    assert "modelPicker" not in _read(path)


def test_uninstall_claude_code_removes_managed_entries(claude_env, monkeypatch):
    settings_path, _ = claude_env
    monkeypatch.setattr(server_helpers, "_remove_ide_login_override", lambda: [])
    settings_path.write_text(json.dumps({
        "model": "fable",
        "permissions": {"defaultMode": "auto"},
    }), encoding="utf-8")
    server_helpers.setup_claude_code()

    result = server_helpers.uninstall_claude_code()

    assert result["changed"] is True
    assert sorted(result["removed"]) == [
        "ANTHROPIC_API_KEY",
        "ANTHROPIC_BASE_URL",
        "model",
        "modelPicker",
    ]
    data = _read(settings_path)
    assert data == {"permissions": {"defaultMode": "auto"}}


def test_uninstall_claude_code_preserves_user_picker_rows(claude_env, monkeypatch):
    settings_path, _ = claude_env
    monkeypatch.setattr(server_helpers, "_remove_ide_login_override", lambda: [])
    settings_path.write_text(json.dumps({
        "model": "sonnet",
        "modelPicker": {
            "options": [{"model": "my-model", "label": "Mine"}],
            "replaceBuiltInOptions": False,
        },
    }), encoding="utf-8")
    server_helpers.setup_claude_code()

    server_helpers.uninstall_claude_code()
    data = _read(settings_path)

    assert data["modelPicker"] == {
        "options": [{"model": "my-model", "label": "Mine"}],
        "replaceBuiltInOptions": False,
    }
    assert "env" not in data
    assert "model" not in data


def test_uninstall_claude_code_keeps_user_anthropic_model(claude_env, monkeypatch):
    settings_path, _ = claude_env
    monkeypatch.setattr(server_helpers, "_remove_ide_login_override", lambda: [])
    settings_path.write_text(json.dumps({
        "env": {
            "ANTHROPIC_BASE_URL": server_helpers.PROXY_URL,
            "ANTHROPIC_API_KEY": "key-router",
            "ANTHROPIC_MODEL": "claude-sonnet-4-6",
        },
        "model": "sonnet",
    }), encoding="utf-8")
    server_helpers.setup_claude_code()

    result = server_helpers.uninstall_claude_code()

    assert sorted(result["removed"]) == [
        "ANTHROPIC_API_KEY",
        "ANTHROPIC_BASE_URL",
        "model",
        "modelPicker",
    ]
    data = _read(settings_path)
    assert data["env"] == {"ANTHROPIC_MODEL": "claude-sonnet-4-6"}
    assert "modelPicker" not in data
    assert "model" not in data
