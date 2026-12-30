import pytest


@pytest.fixture(autouse=True)
def isolate_codex_config(tmp_path, monkeypatch):
    """Never let a test touch the developer's real ~/.codex/config.toml."""
    from config import codex_config

    real = codex_config.get_codex_config_path
    test_path = tmp_path / "codex-config.toml"

    def fake(home=None):
        if home is not None:
            return real(home)
        return str(test_path)

    monkeypatch.setattr(codex_config, "get_codex_config_path", fake)


@pytest.fixture(autouse=True)
def isolate_claude_settings(tmp_path, monkeypatch):
    """Never let a test touch the developer's real ~/.claude/settings.json."""
    from proxy import server_helpers

    monkeypatch.setattr(
        server_helpers,
        "claude_settings_path",
        lambda: str(tmp_path / "claude-settings.json"),
    )


@pytest.fixture(autouse=True)
def isolate_runtime_settings(tmp_path, monkeypatch):
    """Keep the dashboard's saved runtime settings out of the test run.

    Routers read `config.json::runtime` per request, so a developer's own
    `stream_mode` / rate limit would otherwise change how the suite behaves.
    """
    config_path = tmp_path / "runtime-config.json"
    config_path.write_text("{}", encoding="utf-8")
    monkeypatch.setattr("config.runtime_settings._get_config_path", lambda: str(config_path))
    notify_config = tmp_path / "notifications-config.json"
    notify_config.write_text("{}", encoding="utf-8")
    monkeypatch.setattr("config.notifications._get_config_path", lambda: str(notify_config))
    monkeypatch.setattr("config.notifications._get_sound_dir", lambda: tmp_path / "notify-sounds")
    monkeypatch.setattr(
        "config.notifications.play",
        lambda sound=None, force=False: True,
    )
    ui_config = tmp_path / "ui-config.json"
    ui_config.write_text("{}", encoding="utf-8")
    monkeypatch.setattr("proxy.server_helpers._get_config_path", lambda: str(ui_config))
    monkeypatch.setattr("config.recent_dirs._get_config_path", lambda: str(ui_config))


@pytest.fixture(autouse=True)
def isolate_workspace_config(tmp_path, monkeypatch):
    """Keep workspace allowed_roots isolated from the developer's config/agents.json."""
    from config import workspace

    workspace_config = tmp_path / "workspace-config.json"
    workspace_config.write_text("{}", encoding="utf-8")
    monkeypatch.setattr(workspace, "_get_config_path", lambda: str(workspace_config))
    monkeypatch.setattr(workspace, "_legacy_agents_path", lambda: str(tmp_path / "no-agents.json"))


@pytest.fixture(autouse=True)
def pin_platform_system(monkeypatch):
    """Pin platform.system() so a Windows/Linux difference cannot silently break a test.

    Tests that need the Windows branch should monkeypatch platform.system themselves.
    """
    import platform

    monkeypatch.setattr(platform, "system", lambda: "Linux")
