import pytest


@pytest.fixture(autouse=True)
def isolate_runtime_settings(tmp_path, monkeypatch):
    """Keep the dashboard's saved runtime settings out of the test run.

    Routers read `config.json::runtime` per request, so a developer's own
    `stream_mode` / rate limit would otherwise change how the suite behaves.
    """
    config_path = tmp_path / "runtime-config.json"
    config_path.write_text("{}", encoding="utf-8")
    monkeypatch.setattr("config.runtime_settings._get_config_path", lambda: str(config_path))
