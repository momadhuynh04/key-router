import json

import pytest

from config import runtime_settings


@pytest.fixture
def temp_config(tmp_path, monkeypatch):
    config_file = tmp_path / "config.json"
    monkeypatch.setattr(runtime_settings, "_get_config_path", lambda: str(config_file))
    return config_file


def test_defaults_when_missing(temp_config):
    assert runtime_settings.get_runtime() == runtime_settings.DEFAULTS


def test_set_merges_and_keeps_other_config(temp_config):
    temp_config.write_text(json.dumps({"model_mappings": {"claude": "openrouter/x"}}), encoding="utf-8")

    saved = runtime_settings.set_runtime({"stream_mode": "stream", "rate_limit_rpm": 40})

    assert saved["stream_mode"] == "stream"
    assert saved["rate_limit_rpm"] == 40
    assert saved["rate_limit_max_wait_sec"] == runtime_settings.DEFAULTS["rate_limit_max_wait_sec"]
    on_disk = json.loads(temp_config.read_text(encoding="utf-8"))
    assert on_disk["model_mappings"] == {"claude": "openrouter/x"}
    assert on_disk["runtime"]["rate_limit_rpm"] == 40


def test_partial_update_keeps_previous_values(temp_config):
    runtime_settings.set_runtime({"stream_mode": "stream", "rate_limit_rpm": 10})
    saved = runtime_settings.set_runtime({"rate_limit_max_wait_sec": 30})
    assert saved == {
        "stream_mode": "stream",
        "rate_limit_rpm": 10,
        "rate_limit_max_wait_sec": 30,
        "codex_context_window": 0,
    }


def test_invalid_values_rejected(temp_config):
    with pytest.raises(ValueError):
        runtime_settings.set_runtime({"stream_mode": "fast"})
    with pytest.raises(ValueError):
        runtime_settings.set_runtime({"rate_limit_rpm": -1})
    with pytest.raises(ValueError):
        runtime_settings.set_runtime({"rate_limit_rpm": 100001})
    with pytest.raises(ValueError):
        runtime_settings.set_runtime({"rate_limit_max_wait_sec": 3601})
    with pytest.raises(ValueError):
        runtime_settings.set_runtime({"rate_limit_rpm": True})
    with pytest.raises(ValueError):
        runtime_settings.set_runtime({"codex_context_window": 500})
    with pytest.raises(ValueError):
        runtime_settings.set_runtime({"codex_context_window": 10_000_001})


def test_corrupt_file_falls_back_to_defaults(temp_config):
    temp_config.write_text("{not json", encoding="utf-8")
    assert runtime_settings.get_runtime() == runtime_settings.DEFAULTS


def test_untrusted_stored_values_are_coerced(temp_config):
    temp_config.write_text(json.dumps({
        "runtime": {"stream_mode": "turbo", "rate_limit_rpm": "abc", "rate_limit_max_wait_sec": -5}
    }), encoding="utf-8")

    runtime = runtime_settings.get_runtime()

    assert runtime["stream_mode"] == "retry"
    assert runtime["rate_limit_rpm"] == 0
    assert runtime["rate_limit_max_wait_sec"] == 0
