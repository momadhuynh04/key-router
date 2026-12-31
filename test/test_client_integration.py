import json

import pytest
from fastapi.testclient import TestClient

from config import client_models
from config.codex_models import build_model_catalog
from proxy.server import app

client = TestClient(app)

TARGET = "commandcode/deepseek/deepseek-v4.1-flash"
OTHER = "openrouter/anthropic/claude-sonnet-4.5"


@pytest.fixture
def temp_config(tmp_path, monkeypatch):
    path = tmp_path / "config.json"
    path.write_text(json.dumps({
        "model_mappings": {"claude": TARGET, "codex": TARGET},
        "custom_providers": {},
        "runtime": {"stream_mode": "retry"},
    }), encoding="utf-8")
    monkeypatch.setattr(client_models, "_get_config_path", lambda: str(path))
    return path


def _read(path):
    return json.loads(path.read_text(encoding="utf-8"))


def test_save_shared_config_updates_models_and_prunes_legacy_family_mappings(temp_config):
    from config.model_map import ModelMapper

    saved = client_models.save_shared_config(OTHER, [TARGET])
    assert saved == {"default_model": OTHER, "selected": [OTHER, TARGET]}
    data = _read(temp_config)
    assert data["client_models"] == {
        "default_model": OTHER,
        "selected": [OTHER, TARGET],
    }
    assert "model_mappings" not in data
    assert data["runtime"] == {"stream_mode": "retry"}

    # ModelMapper still derives both `claude` and `codex` family fallbacks from client_models.
    mapper = ModelMapper(config_path=str(temp_config))
    assert mapper.get_all()["claude"] == OTHER
    assert mapper.get_all()["codex"] == OTHER
    assert mapper.resolve("claude-sonnet-4-6") == ("openrouter", "anthropic/claude-sonnet-4.5")
    assert mapper.resolve("gpt-5-codex") == ("openrouter", "anthropic/claude-sonnet-4.5")


def test_shared_config_migrates_legacy_per_client_pools(temp_config):
    data = _read(temp_config)
    data["client_models"] = {
        "claude": {"default_model": OTHER, "selected": [OTHER, TARGET]},
        "codex": {"default_model": TARGET, "selected": [TARGET]},
    }
    temp_config.write_text(json.dumps(data), encoding="utf-8")

    conf = client_models.get_shared_config()
    assert conf == {"default_model": OTHER, "selected": [OTHER, TARGET]}
    assert client_models.get_client_config("codex") == conf


def test_get_shared_config_falls_back_to_legacy_mapping(temp_config):
    assert client_models.get_shared_config() == {
        "default_model": TARGET,
        "selected": [TARGET],
    }
    assert client_models.get_exposed_for_client("claude") == [TARGET]
    assert client_models.get_exposed_for_client("codex") == [TARGET]


def test_build_model_catalog_exposes_multiple_direct_models(tmp_path):
    catalog = build_model_catalog(
        mappings={"ignored": "x/y"},
        cache_path=str(tmp_path / "missing.json"),
        exposed_models=[TARGET, OTHER, TARGET],
    )
    models = catalog["models"]
    assert [m["slug"] for m in models] == [TARGET, OTHER]
    assert models[0]["display_name"] == "deepseek-v4.1-flash (kr-commandcode)"
    assert models[1]["display_name"] == "claude-sonnet-4.5 (kr-openrouter)"
    assert [m["priority"] for m in models] == [0, 1]
    assert models[0]["description"] == f"key-router model '{TARGET}'"


def test_client_integration_api_roundtrip(temp_config, monkeypatch):
    monkeypatch.setattr("proxy.server_helpers.claude_code_configured", lambda: True)
    monkeypatch.setattr("config.codex_config.codex_configured", lambda: False)
    monkeypatch.setattr("proxy.server_helpers.client_installed", lambda _id: True)
    synced = []
    monkeypatch.setattr(
        "proxy.server_helpers.sync_claude_model_display",
        lambda **kwargs: synced.append(("claude", kwargs)) or True,
    )
    monkeypatch.setattr(
        "config.codex_config.sync_codex_model_catalog",
        lambda **kwargs: synced.append(("codex", kwargs)) or True,
    )

    response = client.get("/api/client-integration")
    assert response.status_code == 200
    data = response.json()
    assert data["default_model"] == TARGET
    assert data["selected"] == [TARGET]
    assert data["claude"]["configured"] is True
    assert data["claude"]["installed"] is True
    assert data["codex"]["configured"] is False
    assert data["codex"]["installed"] is True
    assert data["claude"]["config_path"].endswith("claude-settings.json")

    response = client.put("/api/client-integration", json={
        "default_model": OTHER,
        "selected": [TARGET, OTHER],
    })
    assert response.status_code == 200
    assert response.json()["default_model"] == OTHER
    assert response.json()["selected"] == [OTHER, TARGET]
    assert synced == [
        ("claude", {"force_default": True}),
        ("codex", {"force_default": True}),
    ]

    response = client.post("/api/client-integration/codex/sync")
    assert response.status_code == 200
    assert synced[-1] == ("codex", {"force_default": False})
    assert response.json()["selected"] == [OTHER, TARGET]


def test_client_integration_reports_installed_flag_per_client(temp_config, monkeypatch):
    monkeypatch.setattr("proxy.server_helpers.claude_code_configured", lambda: False)
    monkeypatch.setattr("config.codex_config.codex_configured", lambda: True)
    monkeypatch.setattr(
        "proxy.server_helpers.client_installed",
        lambda client_id: client_id == "codex",
    )

    response = client.get("/api/client-integration")
    assert response.status_code == 200
    data = response.json()
    assert data["claude"]["installed"] is False
    assert data["codex"]["installed"] is True
    assert data["codex"]["configured"] is True


def test_ide_integration_connect_sync_remove(tmp_path, temp_config, monkeypatch):
    paths = {
        config_dir: tmp_path / config_dir / "User" / "settings.json"
        for config_dir in ("Code", "VSCodium", "Cursor")
    }
    monkeypatch.setattr(
        "proxy.server_helpers._get_ide_settings_path",
        lambda config_dir: str(paths[config_dir]),
    )
    monkeypatch.setattr(
        "proxy.server_helpers.ide_installed",
        lambda ide: ide["id"] in ("vscode", "vscodium"),
    )
    monkeypatch.setattr("proxy.server_helpers.claude_code_configured", lambda: False)
    monkeypatch.setattr("config.codex_config.codex_configured", lambda: False)

    vscode_path = paths["Code"]
    vscode_path.parent.mkdir(parents=True, exist_ok=True)
    vscode_path.write_text(json.dumps({"editor.fontSize": 14}), encoding="utf-8")

    response = client.get("/api/client-integration")
    data = response.json()
    assert set(data["ides"].keys()) == {"vscode", "vscodium", "cursor"}
    from proxy.routers.management import _display_home_path

    assert data["ides"]["vscode"] == {
        "installed": True,
        "configured": False,
        "config_path": _display_home_path(str(vscode_path)),
    }
    assert data["ides"]["cursor"]["installed"] is False

    response = client.post("/api/client-integration/vscode/connect")
    assert response.status_code == 200
    assert response.json()["changed"] is True
    saved = json.loads(vscode_path.read_text(encoding="utf-8"))
    assert saved == {"editor.fontSize": 14, "claudeCode.disableLoginPrompt": True}
    assert response.json()["ides"]["vscode"]["configured"] is True

    response = client.post("/api/client-integration/vscode/sync")
    assert response.status_code == 200
    assert response.json()["changed"] is False

    response = client.post("/api/client-integration/cursor/connect")
    assert response.status_code == 400
    assert "not installed" in response.json()["detail"].lower()

    response = client.delete("/api/settings/integrations/vscode")
    assert response.status_code == 200
    saved = json.loads(vscode_path.read_text(encoding="utf-8"))
    assert saved == {"editor.fontSize": 14}
    assert client.get("/api/client-integration").json()["ides"]["vscode"]["configured"] is False


def test_uninstall_claude_code_leaves_ide_integrations_untouched(tmp_path, temp_config, monkeypatch):
    claude_path = tmp_path / "claude-settings.json"
    ide_path = tmp_path / "Code" / "User" / "settings.json"
    ide_path.parent.mkdir(parents=True, exist_ok=True)
    claude_path.write_text(json.dumps({
        "env": {"ANTHROPIC_BASE_URL": "http://127.0.0.1:8082", "ANTHROPIC_API_KEY": "key-router"},
    }), encoding="utf-8")
    ide_path.write_text(json.dumps({"claudeCode.disableLoginPrompt": True}), encoding="utf-8")
    monkeypatch.setattr("proxy.server_helpers.claude_settings_path", lambda: str(claude_path))
    monkeypatch.setattr("proxy.server_helpers._get_ide_settings_path", lambda _dir: str(ide_path))

    response = client.delete("/api/settings/integrations/claude-code")
    assert response.status_code == 200
    assert json.loads(ide_path.read_text(encoding="utf-8")) == {"claudeCode.disableLoginPrompt": True}


def test_post_recent_dirs_remembers_existing_folder(tmp_path):
    folder = tmp_path / "skills-project"
    folder.mkdir()
    response = client.post("/api/recent-dirs", json={"path": str(folder)})
    assert response.status_code == 200
    assert response.json()["dirs"][0] == str(folder)

    missing = client.post("/api/recent-dirs", json={"path": str(tmp_path / "missing")})
    assert missing.status_code == 400


def test_client_integration_rejects_unknown_client(temp_config):
    response = client.post("/api/client-integration/nope/sync")
    assert response.status_code == 404


def test_client_integration_connect(temp_config, monkeypatch):
    monkeypatch.setattr("proxy.server_helpers.claude_code_configured", lambda: False)
    monkeypatch.setattr("config.codex_config.codex_configured", lambda: False)
    monkeypatch.setattr("proxy.server_helpers.client_installed", lambda _id: True)
    monkeypatch.setattr("proxy.server_helpers.setup_claude_code", lambda force_default=False: True)
    monkeypatch.setattr("proxy.routers.management.setup_codex_config", lambda **kwargs: True)
    monkeypatch.setattr("proxy.routers.management.persist_codex_env_var", lambda: True)

    response = client.post("/api/client-integration/claude/connect")
    assert response.status_code == 200
    assert response.json()["changed"] is True

    response = client.post("/api/client-integration/codex/connect")
    assert response.status_code == 200
    assert response.json()["changed"] is True


def test_client_integration_connect_rejects_uninstalled_client(temp_config, monkeypatch):
    called = []
    monkeypatch.setattr("proxy.server_helpers.client_installed", lambda client_id: client_id != "codex")
    monkeypatch.setattr("proxy.server_helpers.setup_claude_code", lambda force_default=False: called.append("claude") or True)
    monkeypatch.setattr("proxy.routers.management.setup_codex_config", lambda **kwargs: called.append("codex") or True)

    response = client.post("/api/client-integration/codex/connect")
    assert response.status_code == 400
    assert "not installed" in response.json()["detail"].lower()
    assert called == []


def test_store_normalize_migrates_legacy_config_and_preserves_custom_aliases(tmp_path):
    from config.store import migrate_config_file, read_config

    cfg = tmp_path / "config.json"
    cfg.write_text(json.dumps({
        "model_mappings": {
            "claude": TARGET,
            "codex": TARGET,
            "special-alias": OTHER,
        },
        "ide_detected": {
            "vscode": {
                "binary": "/usr/bin/code",
                "version": "1.129.1",
                "name": "VS Code",
                "config_dir": "Code",
                "supports_claude_extension": True,
            }
        },
        "codex_cli_detected": {
            "binary": "/usr/bin/codex",
            "version": "0.180.0",
            "name": "Codex CLI",
        },
        "runtime": {"stream_mode": "stream"},
        "image_limits": {"enable": True, "max_images": 50},
        "recent_dirs": ["/a", "/a", ""],
    }), encoding="utf-8")

    assert migrate_config_file(str(cfg)) is True
    data = read_config(str(cfg))

    assert data["client_models"] == {"default_model": TARGET, "selected": [TARGET]}
    # Redundant claude/codex removed, explicit custom alias preserved
    assert data["model_mappings"] == {"special-alias": OTHER}
    # Legacy split detection keys migrated into unified `detected`
    assert "ide_detected" not in data
    assert "codex_cli_detected" not in data
    assert data["detected"]["clients"]["codex"]["binary"] == "/usr/bin/codex"
    assert data["detected"]["ides"]["vscode"]["supports_codex_extension"] is True
    # Missing defaults filled
    assert data["runtime"]["codex_context_window"] == 0
    assert data["image_limits"]["max_bytes"] == 28_000_000
    assert data["recent_dirs"] == ["/a"]
    # Second run is a no-op
    assert migrate_config_file(str(cfg)) is False


def test_unified_clients_detect_and_symmetric_client_endpoints(tmp_path, monkeypatch):
    from proxy import server_helpers

    cfg = tmp_path / "detect-config.json"
    cfg.write_text("{}", encoding="utf-8")
    monkeypatch.setattr(server_helpers, "_get_config_path", lambda: str(cfg))
    monkeypatch.setattr(
        "proxy.server._detect_clients",
        lambda: {
            "claude": {"binary": "/bin/claude", "version": "2.1.358", "name": "Claude Code", "last_detected": "t"},
            "codex": {"binary": "/bin/codex", "version": "0.180.0", "name": "Codex CLI", "last_detected": "t"},
        },
    )
    monkeypatch.setattr(
        "proxy.server._detect_ides",
        lambda: {
            "vscode": {
                "binary": "/bin/code",
                "version": "1.129.1",
                "name": "VS Code",
                "config_dir": "Code",
                "supports_claude_extension": True,
                "supports_codex_extension": True,
                "last_detected": "t",
            }
        },
    )
    monkeypatch.setattr(
        "proxy.server._detect_client",
        lambda cid: {"binary": f"/bin/{cid}", "version": "1.0", "name": cid, "last_detected": "t"},
    )

    resp = client.get("/api/clients-detect")
    assert resp.status_code == 200
    body = resp.json()
    assert set(body["clients"].keys()) == {"claude", "codex"}
    assert body["ides"]["vscode"]["supports_codex_extension"] is True

    saved = json.loads(cfg.read_text(encoding="utf-8"))
    assert "ide_detected" not in saved
    assert "codex_cli_detected" not in saved
    assert saved["detected"]["clients"]["claude"]["binary"] == "/bin/claude"
    assert saved["detected"]["clients"]["codex"]["binary"] == "/bin/codex"
    assert saved["detected"]["ides"]["vscode"]["binary"] == "/bin/code"

    # Symmetric individual endpoints keep working
    assert client.get("/api/claude-detect").json()["detected"]["binary"] == "/bin/claude"
    assert client.get("/api/codex-detect").json()["detected"]["binary"] == "/bin/codex"

