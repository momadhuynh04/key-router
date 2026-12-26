import json

import pytest

from config import custom_providers
from config import secrets as secret_store
from config.provider_migrations import migrate_commandcode_custom_provider
from provider.commandcode.adapter import (
    DEFAULT_BASE_URL,
    FALLBACK_MODELS,
    CommandCodeProvider,
)
from proxy.router import provider_router


@pytest.fixture
def env(tmp_path, monkeypatch):
    config_path = tmp_path / "config.json"
    config_path.write_text("{}", encoding="utf-8")
    secrets_path = tmp_path / "secrets.json"
    monkeypatch.setattr(
        custom_providers, "_get_config_path", lambda: str(config_path)
    )
    monkeypatch.setattr(
        secret_store, "_get_secrets_path", lambda: str(secrets_path)
    )
    custom_providers.invalidate_custom_providers_cache()
    yield config_path, secrets_path
    custom_providers.invalidate_custom_providers_cache()


def test_commandcode_is_a_builtin_key_and_base_url(env):
    assert "commandcode" in secret_store.BUILTIN_KEYS
    assert (
        secret_store.default_builtin_base_url("commandcode")
        == "https://api.commandcode.ai/provider/v1"
    )


def test_commandcode_provider_uses_builtin_key_and_preserves_slash_model(env):
    secret_store.set_builtin_key("commandcode", "sk-commandcode")
    provider = CommandCodeProvider(target_model="deepseek/deepseek-v4.1-flash")

    assert isinstance(provider, CommandCodeProvider)
    assert provider.target_model == "deepseek/deepseek-v4.1-flash"
    assert provider.base_url == DEFAULT_BASE_URL
    assert provider.api_key == "sk-commandcode"


def test_commandcode_base_url_override_is_used(env):
    secret_store.set_builtin_key("commandcode", "sk-commandcode")
    secret_store.set_builtin_base_url("commandcode", "https://mirror.example/v1/")

    provider = CommandCodeProvider(target_model="gpt-6.3-astra")

    assert provider.base_url == "https://mirror.example/v1"


def test_router_resolves_commandcode_directly_and_builds_provider(env):
    secret_store.set_builtin_key("commandcode", "sk-commandcode")

    assert provider_router._resolve("commandcode/deepseek/deepseek-v4.1-flash") == (
        "commandcode",
        "deepseek/deepseek-v4.1-flash",
    )
    for getter in (
        provider_router.get_provider,
        provider_router.get_provider_for_anthropic,
        provider_router.get_provider_for_openai,
    ):
        provider = getter("commandcode/deepseek/deepseek-v4.1-flash")
        assert isinstance(provider, CommandCodeProvider)
        assert provider.target_model == "deepseek/deepseek-v4.1-flash"


def test_custom_provider_id_commandcode_is_rejected(env):
    spec = {
        "id": "commandcode",
        "display_name": "Command Code",
        "provider_api": "openai_compatible",
        "base_url": "https://api.commandcode.ai/provider/v1",
        "models": [{"id": "m", "name": "M"}],
    }
    with pytest.raises(ValueError, match="conflicts with built-in provider"):
        custom_providers.validate_spec(spec)


def test_fallback_models_cover_existing_custom_provider_models():
    assert "deepseek/deepseek-v4.1-flash" in FALLBACK_MODELS
    assert "z-ai/glm-5.3-flash" in FALLBACK_MODELS
    assert "meta/muse-ember-1.1" in FALLBACK_MODELS


def test_migration_folds_existing_custom_commandcode_provider(env):
    config_path, secrets_path = env
    config_path.write_text(
        json.dumps({
            "model_mappings": {
                "codex": "command-code-openai/deepseek/deepseek-v4.1-flash",
                "claude": "command-code-openai/z-ai/glm-5.3-flash",
                "other": "nvidia-nim/minimaxai/minimax-m3.1-flash",
            },
            "custom_providers": {
                "command-code-openai": {
                    "id": "command-code-openai",
                    "display_name": "command-code-openai",
                    "provider_api": "openai_compatible",
                    "base_url": "https://api.commandcode.ai/provider/v1/",
                    "models": [{"id": "deepseek/deepseek-v4.1-flash", "name": "DS"}],
                },
                "nvidia-nim": {
                    "id": "nvidia-nim",
                    "display_name": "NVIDIA NIM",
                    "provider_api": "openai_compatible",
                    "base_url": "https://integrate.api.nvidia.com/v1",
                    "models": [{"id": "m", "name": "M"}],
                },
            },
        }),
        encoding="utf-8",
    )
    secrets_path.write_text(
        json.dumps({"custom_keys": {"command-code-openai": "sk-migrated"}}),
        encoding="utf-8",
    )

    assert migrate_commandcode_custom_provider() is True

    saved = json.loads(config_path.read_text(encoding="utf-8"))
    assert list(saved["custom_providers"]) == ["nvidia-nim"]
    assert saved["model_mappings"] == {
        "codex": "commandcode/deepseek/deepseek-v4.1-flash",
        "claude": "commandcode/z-ai/glm-5.3-flash",
        "other": "nvidia-nim/minimaxai/minimax-m3.1-flash",
    }
    secrets_data = json.loads(secrets_path.read_text(encoding="utf-8"))
    assert secrets_data["keys"]["commandcode"] == "sk-migrated"
    assert "command-code-openai" not in secrets_data.get("custom_keys", {})

    assert migrate_commandcode_custom_provider() is False
