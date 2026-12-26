"""Command Code built-in provider (OpenAI-compatible).

The provider endpoint carries the full upstream model id in the path
(`deepseek/deepseek-v4.1-flash`, `z-ai/glm-5.3-flash`, ...), so direct addressing
must keep everything after `commandcode/` untouched.
"""

from typing import List

from config.secrets import get_builtin_base_url, get_builtin_key
from provider.openai_base import OpenAIBaseProvider

DEFAULT_BASE_URL = "https://api.commandcode.ai/provider/v1"

# Used when the key is missing or the /models lookup fails; the live list comes
# from `GET <base>/models` once a key is configured.
FALLBACK_MODELS: List[str] = [
    "deepseek/deepseek-v4.1-flash",
    "z-ai/glm-5.3-flash",
    "meta/muse-ember-1.1",
]


class CommandCodeProvider(OpenAIBaseProvider):
    supports_openai: bool = True

    def __init__(self, target_model: str):
        super().__init__(
            target_model=target_model,
            base_url=get_builtin_base_url("commandcode").rstrip("/"),
            api_key=get_builtin_key("commandcode"),
        )
