import json

import pytest

from proxy import server_helpers


TARGET = "commandcode/deepseek/deepseek-v4.1-flash"
LABEL = "deepseek-v4.1-flash (kr-commandcode)"


@pytest.fixture
def claude_path(tmp_path, monkeypatch):
    path = tmp_path / "claude-settings.json"
    monkeypatch.setattr(server_helpers, "claude_settings_path", lambda: str(path))
    monkeypatch.setattr(server_helpers, "_claude_route_for_settings", lambda data: ("kr-claude", TARGET))
    return path


def _read(path):
    return json.loads(path.read_text(encoding="utf-8"))


def test_claude_slug_prefixes_builtin_aliases_only():
    assert server_helpers._claude_slug("claude") == "kr-claude"
    assert server_helpers._claude_slug("fable") == "kr-fable"
    assert server_helpers._claude_slug("opus") == "kr-opus"
    assert server_helpers._claude_slug("claude-sonnet-4-5") == "claude-sonnet-4-5"


def test_claude_behaves_as_follows_selected_family():
    assert server_helpers._claude_behaves_as("fable") == "claude-fable-5-1"
    assert server_helpers._claude_behaves_as("sonnet") == "claude-sonnet-4-6"
    assert server_helpers._claude_behaves_as("claude-opus-5") == "claude-opus-4-8"
    assert server_helpers._claude_behaves_as("haiku") == "claude-haiku-4-5"
    assert server_helpers._claude_behaves_as(None) == "claude-sonnet-4-6"


def test_claude_route_uses_mapping_and_prefixes_family(monkeypatch):
    class FakeMapper:
        def get_all(self):
            return {"claude": TARGET, "codex": "commandcode/other"}

        def match(self, model):
            if model == "fable":
                return "claude", TARGET
            return "claude", TARGET

    monkeypatch.setattr("config.model_map.model_mapper", FakeMapper())
    assert server_helpers._claude_route_for_settings({"model": "fable"}) == ("kr-claude", TARGET)
    assert server_helpers._claude_route_for_settings({}) == ("kr-claude", TARGET)


def test_claude_route_keeps_exact_model_route(monkeypatch):
    exact = "claude-sonnet-4-5"

    class FakeMapper:
        def get_all(self):
            return {"claude": TARGET, exact: "openrouter/anthropic/claude-sonnet-4.5"}

        def match(self, model):
            return exact, "openrouter/anthropic/claude-sonnet-4.5"

    monkeypatch.setattr("config.model_map.model_mapper", FakeMapper())
    assert server_helpers._claude_route_for_settings({"model": exact}) == (
        exact,
        "openrouter/anthropic/claude-sonnet-4.5",
    )


def test_setup_claude_env_adds_model_picker_and_preserves_user_settings(claude_path):
    claude_path.write_text(json.dumps({
        "model": "fable",
        "permissions": {"defaultMode": "auto"},
        "env": {"KEEP_ME": "yes"},
    }), encoding="utf-8")

    assert server_helpers._setup_claude_env() is True
    data = _read(claude_path)

    assert data["model"] == "fable"
    assert data["permissions"] == {"defaultMode": "auto"}
    assert data["env"]["KEEP_ME"] == "yes"
    assert data["env"]["ANTHROPIC_BASE_URL"] == server_helpers.PROXY_URL
    assert data["env"]["ANTHROPIC_API_KEY"] == "key-router"
    assert data["env"]["ANTHROPIC_MODEL"] == "kr-claude"
    picker = data["modelPicker"]
    assert picker["replaceBuiltInOptions"] is True
    assert len(picker["options"]) == 1
    option = picker["options"][0]
    assert option == {
        "model": "kr-claude",
        "label": LABEL,
        "description": f"key-router route 'kr-claude' -> {TARGET}",
        "behavesAs": "claude-fable-5-1",
    }

    assert server_helpers._setup_claude_env() is False


def test_setup_claude_env_keeps_user_model_picker_rows(claude_path):
    claude_path.write_text(json.dumps({
        "model": "sonnet",
        "modelPicker": {
            "options": [{"model": "my-model", "label": "Mine"}],
            "replaceBuiltInOptions": False,
        },
    }), encoding="utf-8")

    server_helpers._setup_claude_env()
    data = _read(claude_path)

    picker = data["modelPicker"]
    assert picker["replaceBuiltInOptions"] is False
    assert [row["model"] for row in picker["options"]] == ["my-model", "kr-claude"]
    assert picker["options"][1]["behavesAs"] == "claude-sonnet-4-6"


def test_sync_claude_model_display_updates_label_on_route_change(claude_path, monkeypatch):
    claude_path.write_text(json.dumps({
        "env": {
            "ANTHROPIC_BASE_URL": server_helpers.PROXY_URL,
            "ANTHROPIC_API_KEY": "key-router",
        },
        "model": "fable",
    }), encoding="utf-8")
    monkeypatch.setattr(server_helpers, "_claude_route_for_settings", lambda data: ("kr-claude", TARGET))
    server_helpers.sync_claude_model_display()
    assert _read(claude_path)["modelPicker"]["options"][0]["label"] == LABEL

    new_target = "openrouter/anthropic/claude-sonnet-4.5"
    monkeypatch.setattr(
        server_helpers, "_claude_route_for_settings", lambda data: ("kr-claude", new_target)
    )
    assert server_helpers.sync_claude_model_display() is True
    assert (
        _read(claude_path)["modelPicker"]["options"][0]["label"]
        == "claude-sonnet-4.5 (kr-openrouter)"
    )


def test_sync_claude_model_display_ignores_unconfigured_settings(tmp_path):
    path = tmp_path / "other.json"
    path.write_text(json.dumps({
        "env": {"ANTHROPIC_BASE_URL": "https://api.anthropic.com"},
        "model": "fable",
    }), encoding="utf-8")
    assert server_helpers.sync_claude_model_display(str(path)) is False
    assert "modelPicker" not in _read(path)


def test_uninstall_claude_code_removes_managed_model_picker_and_env_model(claude_path, monkeypatch):
    monkeypatch.setattr(server_helpers, "_remove_ide_login_override", lambda: [])
    claude_path.write_text(json.dumps({
        "model": "fable",
        "permissions": {"defaultMode": "auto"},
    }), encoding="utf-8")
    server_helpers._setup_claude_env()

    result = server_helpers.uninstall_claude_code()

    assert result["changed"] is True
    assert sorted(result["removed"]) == [
        "ANTHROPIC_API_KEY",
        "ANTHROPIC_BASE_URL",
        "ANTHROPIC_MODEL",
        "modelPicker",
    ]
    data = _read(claude_path)
    assert data == {"model": "fable", "permissions": {"defaultMode": "auto"}}


def test_uninstall_claude_code_preserves_user_picker_rows(claude_path, monkeypatch):
    monkeypatch.setattr(server_helpers, "_remove_ide_login_override", lambda: [])
    claude_path.write_text(json.dumps({
        "model": "sonnet",
        "modelPicker": {
            "options": [{"model": "my-model", "label": "Mine"}],
            "replaceBuiltInOptions": False,
        },
    }), encoding="utf-8")
    server_helpers._setup_claude_env()

    server_helpers.uninstall_claude_code()
    data = _read(claude_path)

    assert data["modelPicker"] == {
        "options": [{"model": "my-model", "label": "Mine"}],
        "replaceBuiltInOptions": False,
    }
    assert "env" not in data


def test_uninstall_claude_code_keeps_user_anthropic_model(claude_path, monkeypatch):
    monkeypatch.setattr(server_helpers, "_remove_ide_login_override", lambda: [])
    claude_path.write_text(json.dumps({
        "env": {
            "ANTHROPIC_BASE_URL": server_helpers.PROXY_URL,
            "ANTHROPIC_API_KEY": "key-router",
            "ANTHROPIC_MODEL": "claude-sonnet-4-6",
        },
        "model": "sonnet",
    }), encoding="utf-8")

    result = server_helpers.uninstall_claude_code()

    assert sorted(result["removed"]) == ["ANTHROPIC_API_KEY", "ANTHROPIC_BASE_URL"]
    assert _read(claude_path)["env"] == {"ANTHROPIC_MODEL": "claude-sonnet-4-6"}
