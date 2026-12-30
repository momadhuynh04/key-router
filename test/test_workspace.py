import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from config import workspace
from proxy.app import create_app


def test_allowed_roots_roundtrip(tmp_path, monkeypatch):
    cfg = tmp_path / "config.json"
    cfg.write_text("{}", encoding="utf-8")
    monkeypatch.setattr(workspace, "_get_config_path", lambda: str(cfg))

    assert workspace.get_allowed_roots() == []
    roots = workspace.set_allowed_roots([str(tmp_path), str(tmp_path)])
    assert roots == [str(tmp_path.resolve())]
    assert workspace.get_allowed_roots() == [str(tmp_path.resolve())]
    saved = json.loads(cfg.read_text(encoding="utf-8"))
    assert saved["allowed_roots"] == [str(tmp_path.resolve())]


def test_allowed_roots_falls_back_to_legacy_agents_json(tmp_path, monkeypatch):
    cfg = tmp_path / "config.json"
    cfg.write_text("{}", encoding="utf-8")
    legacy = tmp_path / "agents.json"
    legacy.write_text(json.dumps({"allowed_roots": [str(tmp_path)]}), encoding="utf-8")
    monkeypatch.setattr(workspace, "_get_config_path", lambda: str(cfg))
    monkeypatch.setattr(workspace, "_legacy_agents_path", lambda: str(legacy))

    assert workspace.get_allowed_roots() == [str(tmp_path.resolve())]
    assert workspace.migrate_legacy_agents_config() is True
    assert json.loads(cfg.read_text(encoding="utf-8"))["allowed_roots"] == [str(tmp_path.resolve())]
    assert workspace.migrate_legacy_agents_config() is False


def test_resolve_fenced_path_rejects_outside_and_symlink_escape(tmp_path, monkeypatch):
    cfg = tmp_path / "config.json"
    cfg.write_text("{}", encoding="utf-8")
    monkeypatch.setattr(workspace, "_get_config_path", lambda: str(cfg))
    root = tmp_path / "root"
    root.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    workspace.set_allowed_roots([str(root)])

    assert workspace.resolve_fenced_path(str(root)) == root.resolve()
    with pytest.raises(ValueError, match="outside allowed_roots"):
        workspace.resolve_fenced_path(str(outside))
    link = root / "link"
    try:
        link.symlink_to(outside)
    except OSError:
        pytest.skip("symlinks unavailable")
    with pytest.raises(ValueError, match="outside allowed_roots"):
        workspace.resolve_fenced_path(str(link))


def test_allowed_roots_api_and_settings_dto(tmp_path, monkeypatch):
    cfg = tmp_path / "config.json"
    cfg.write_text("{}", encoding="utf-8")
    monkeypatch.setattr(workspace, "_get_config_path", lambda: str(cfg))
    client = TestClient(create_app())

    assert client.get("/api/allowed-roots").json() == {"allowed_roots": []}
    resp = client.put("/api/allowed-roots", json={"allowed_roots": [str(tmp_path)]})
    assert resp.status_code == 200
    assert resp.json()["allowed_roots"] == [str(tmp_path.resolve())]
    assert client.get("/api/allowed-roots").json()["allowed_roots"] == [str(tmp_path.resolve())]

    settings = client.get("/api/settings").json()
    assert settings["allowed_roots"] == [str(tmp_path.resolve())]
