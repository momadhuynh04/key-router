# key-router Architecture

This document declares the overall project architecture. Installation and feature setup live in
[README.md](README.md); detailed coding-agent instructions and invariants live in [AGENTS.md](AGENTS.md).

## 1. Overview

key-router consists of two independent services and one frontend:

| Service | Default | Entry point | Role |
| --- | --- | --- | --- |
| Proxy + dashboard | `http://127.0.0.1:8082` | `proxy/server.py` (`app = create_app()`) | Anthropic/OpenAI/Responses ingress, protocol translation, provider calls, serves `webui/dist` |
| Agent bridge | `http://127.0.0.1:8083/v1` | `bridge/__main__.py` (`python -m bridge`) | OpenAI-compatible frontend that runs Claude Code headless as an agent (spawns CLI) |
| Vite dev server | `http://localhost:5173` | `webui/` | HMR during development; proxies `/api` and `/v1` to `:8082` |

The proxy data path performs **no authentication and spawns nothing**. Only the bridge spawns CLI
processes, and only for configured agents inside `agents.json::allowed_roots`.

## 2. Main request flow

```
Claude Code   POST /v1/messages            ─┐
Codex         POST /v1/responses            ├─→ proxy/routers/* → ingress translation
OpenAI client POST /v1/chat/completions    ─┘        ↓
                                             AnthropicRequest (internal format)
                                                       ↓
                                             ModelMapper.resolve(requested_model)
                                                       ↓  ("provider/target-model")
                                             ProviderRouter.get_provider*()
                                                       ↓
                                    provider adapter (OpenAIBaseProvider / Anthropic-native)
                                                       ↓
                                    upstream API → AnthropicResponse / Anthropic SSE
                                                       ↓
                                 ingress back-translation → client-native response
```

**The internal wire format is always Anthropic Messages.** Every ingress converts requests to
`models/anthropic.py`; every provider adapter emits Anthropic-shaped responses and SSE events; the
ingress converts back to the client protocol.

### Two request paths per protocol

- `ProviderRouter.get_provider_for_anthropic()` — uses a native Anthropic adapter when available
  (OpenRouter `/api/v1/messages`, DeepSeek `/anthropic`, custom `anthropic`).
- `ProviderRouter.get_provider_for_openai()` / `get_provider()` — uses an OpenAI-compatible adapter
  (`OpenAIBaseProvider`: Chat Completions + local Anthropic ↔ OpenAI translation).

Providers declare `supports_anthropic` / `supports_openai`; `OpenAIBaseProvider` implements full
tool, image, thinking and SSE translation.

### Feature flows

- **Model mapping**: `config/model_map.py` resolves exact match → tier keyword → family fallback
  (`claude`, `codex`) → error. Direct custom-provider form `<custom-id>/<model>` is resolved in
  `proxy/router.py` before `ModelMapper`.
- **Client model exposure**: `config/client_models.py` stores one shared
  `config.json::client_models` (`default_model` + `selected` direct `provider/model` ids used by
  both Claude Code and Codex; legacy per-client configs migrate on read) and keeps legacy
  `model_mappings` family routes in sync. `config/available_models.py` caches provider model lists
  (`/api/available-models`, `?force=true` refreshes). `proxy/server_helpers.py` writes exposed
  models as Claude `modelPicker` rows without pinning `ANTHROPIC_MODEL`; `config/codex_models.py`
  builds a Codex catalog with one direct-slug entry per exposed model. Clients send the chosen
  direct id; `ProviderRouter._resolve_direct()` bypasses mappings. Changes require a new
  client session/reload/restart; there is no live push into a running client.
- **No built-in web search**: proxy tools/MCP servers are passed through as normal tools. There is
  no `web_search` injection, streaming interceptor or hosted-search side-query handler.
- **Compaction and auxiliary calls**: `proxy/turn_detection.py` classifies requests as real agent
  turns vs Claude Code side queries/auto-mode classifier/helpers and compactions; auxiliary calls
  and compactions never trigger notifications.
- **Image context**: `proxy/image_context.py::prune()` runs on `AnthropicRequest` in all three
  ingresses after conversion and before `translate_request`. It replaces the oldest images with a
  placeholder/drop, never breaks `tool_use`/`tool_result` pairing, always keeps the newest
  `keep_recent` images and prefers keeping `cache_control`-marked images.
- **Context recovery**: `proxy/context_recovery.py` wraps providers at the router boundary; on
  context-length errors it calls `proxy/context_shrink.py` to safely shrink the request (old images
  → oversized `tool_result` text → oldest turn groups) and retries.
- **Notifications**: `config/notifications.py` plays async audio with a 0.75 s debounce.
  `proxy/turn_detection.py::should_notify()` only allows real agent requests (non-web tools, not a
  side query/classifier/compaction), and routers only notify when the response ends without a tool
  call.
- **Rate limiting**: `proxy/rate_limit.py` wraps the provider at every ingress; retries and nested
  provider calls count against the per-minute window.
- **Streaming usage and errors**: providers report real or estimated usage in streams;
  `proxy/errors.py` normalises upstream errors, especially `context_length_exceeded`; in-stream
  errors are not converted into truncation.

### Agent bridge

```
Open WebUI → POST :8083/v1/chat/completions
  → bridge/directives.py parse /start /stop /call /agents
  → bridge/app.py resolve agent + session
  → bridge/registry.py build argv (all CLI flag knowledge)
  → bridge/runner.py spawn `claude -p --output-format stream-json` (prompt via stdin)
  → bridge/sse.py turn JSONL events into markdown + OpenAI SSE chunks
  → bridge/sessions.py persist binding/session in bridge/state.json
```

The bridge **does not import `proxy/` or `config/`** (it can be split into its own repo).
`runner.proxy_env()` sets `ANTHROPIC_BASE_URL` locally for the child process.

### Personal tools

```
WebUI Tools tab → proxy/tools_hub.py + config/tools.py
  → download GitHub tarball or copy local folder into tools/<id>/
  → allocate loopback port + session token + env from secrets.json::tool_keys
  → spawn process, write log to .key-router/logs/<id>.log
  → iframe in dashboard; API calls validated by X-Tool-Token
```

Tools are standalone sub-apps (sample: `tools/git-tool/`) with `tool.json`, bound to `127.0.0.1`
and importing nothing from `proxy/` or `config/`.

### Test lab

`proxy/testlab.py` runs headless agents inside the proxy (reuses `bridge.runner`/`registry`/`sse`,
no bridge process needed). Workdirs are fenced by `allowed_roots`; artifacts go to
`<workdir>/.key-router-testlab/<run-id>/`; only one run is active at a time. Scenarios:
`quick-check`, `image-pruning`.

### Skills

`config/skills.py` manages filesystem skills for Claude Code/Codex (global/project), toggles via
`.disabled/`, installs from the marketplace with `npx skills@1.7.0 --copy`; project scope is fenced
by `allowed_roots`.

### Frontend

`webui/src/` uses only React + Tailwind, no router or extra libraries. `App.tsx` holds the tab shell
(clients, providers, testlab, tools, skills, agents, settings); each panel is its own component
(`ClientIntegrationPanel`, `AgentModal`, `BridgePanel`, `SkillsPanel`, `CustomProvidersPanel`,
`CustomProviderModal`, `SettingsPanel`, `TestLabPanel`, `ToolsPanel`). Data comes from
`fetch('/api/...')`; styling uses Tailwind utilities and tokens in `index.css`. Production output in
`webui/dist` is mounted by the proxy at `/`.

## 3. Module map

### `proxy/`

| File | Responsibility |
| --- | --- |
| `app.py` | `create_app()`: CORS, routers, `/v1/*` fallback, mounts `webui/dist` |
| `server.py` | `app = create_app()` + compatibility shims for tests patching `proxy.server.*` |
| `router.py` | `provider_router` singleton; custom direct form → `ModelMapper` → adapter |
| `routers/anthropic.py` | `/v1/messages`, `/v1/messages/count_tokens`, agentic retry, notifications |
| `routers/openai.py` | `/v1/chat/completions`, `GET /v1/models` (OpenAI clients) |
| `routers/responses.py` | `/v1/responses` (Codex native), tool unwrapping, agentic retry, notifications |
| `routers/management.py` | `/api/models`, `/api/available-models`, `/api/client-integration`, IDE/Codex setup, custom-provider CRUD, folder picker |
| `routers/agents.py` | `agents.json` API and bridge lifecycle (start/stop/status/logs) |
| `routers/skills.py` | `/api/skills*`: list, marketplace, install, toggle, delete, preview |
| `routers/settings.py` | `/api/settings*`: keys, base URLs, runtime, notifications, image limits, integrations |
| `routers/testlab.py` | API for headless Claude Code/Codex runs |
| `routers/tools.py` | API for personal tools: install/setup/start/stop/logs/uninstall/credentials |
| `testlab.py` | Test-run domain: prompt, registry, JSONL parsing, artifacts and checks |
| `tools_hub.py` | Personal-tool domain: tarball install, safe extract, port, process, env mapping |
| `process_utils.py` | `kill_tree`, `pid_alive`, `reap`, `spawn_kwargs`, `tail_file` |
| `openai_ingress.py` | OpenAI Chat ↔ Anthropic translation + SSE chunks |
| `responses_ingress.py` | Responses ↔ Anthropic translation, typed SSE, thinking ↔ reasoning, tool unwrap/rescue |
| `server_helpers.py` | IDE detection/launch, merge `~/.claude/settings.json` + IDE settings, Claude model label |
| `errors.py` | Anthropic/OpenAI/Responses error shapes, normalise upstream/context errors |
| `context_shrink.py` | Pairing-safe request shrinking on context-length errors |
| `context_recovery.py` | Retry wrappers `call_with_context_recovery`, `stream_with_context_recovery` |
| `token_estimate.py` | Token estimation fallback for streaming usage |
| `retry.py` | `AGENTIC_RETRY_ATTEMPTS = 3` and retry helpers |
| `image_utils.py` | Internal image block conversions |
| `image_context.py` | Per-request image pruning; keeps `keep_recent`/`cache_control` |
| `turn_detection.py` | Distinguishes real agent turns from side queries/classifiers/compactions; notification gate |
| `rate_limit.py` | Per-minute request limiter wrapping the provider |

### `provider/`

| File | Responsibility |
| --- | --- |
| `base.py` | `BaseProvider` ABC (`translate_request`, `translate_response`, `stream`, `generate`) + `anthropic_wire_body()` |
| `openai_base.py` | Shared Anthropic ↔ OpenAI Chat translation, tool-schema sanitising, DeepSeek/thinking handling, SSE |
| `openrouter/adapter.py` | `OpenRouterProvider` + `OpenRouterAnthropicProvider` |
| `deepseekplatform/adapter.py` | `DeepSeekAnthropicProvider` + `DeepSeekOpenAIProvider` |
| `googleaistudio/adapter.py` | Gemini `generateContent`/SSE, schema sanitising, `thoughtSignature` cache |
| `commandcode/adapter.py` | Built-in `CommandCodeProvider`; fallback model list |
| `custom/adapter.py` | `GenericOpenAIProvider`, `GenericAnthropicProvider` |
| `CUSTOM_PROVIDER_GUIDE.md` | Guide for adding a provider in code |

### `config/`

| File | Responsibility |
| --- | --- |
| `settings.py` | `.env` reader: `host`, `port` |
| `secrets.py` | `secrets.json` store: keys, custom keys, base URLs, tool keys; masked previews, atomic `0600` writes |
| `model_map.py` | `ModelMapper`: route resolution and family fallback |
| `custom_providers.py` | Custom-provider CRUD in `config.json`; keys via `secrets.py` |
| `codex_config.py` | Merge `~/.codex/config.toml`: `wire_api=responses`, `model_catalog_json`, context window, env key |
| `codex_models.py` | Generates `~/.codex/key-router-models.json` from exposed direct models (legacy mappings fallback) |
| `client_models.py` | `config.json::client_models`: shared default + selected direct models for both clients; keeps `model_mappings` family routes in sync |
| `available_models.py` | Cached model lists for built-in/custom providers (`/api/available-models`) |
| `runtime_settings.py` | `config.json::runtime`: `stream_mode`, rate limit, `codex_context_window` |
| `image_limits.py` | `config.json::image_limits` |
| `notifications.py` | `config.json::notifications`, generated default WAV, sound uploads, playback |
| `tools.py` | Registry `.key-router/tools.json`, `tool.json` manifests, runtime/log/data paths |
| `provider_migrations.py` | Startup migration folding legacy Command Code custom providers into the built-in one |
| `skills.py` | Claude Code/Codex skill management and marketplace installs |
| `recent_dirs.py` | Last 8 project folders remembered by the Skills tab |
| `logging.py` | Shared logger |

### Other directories

```
models/           anthropic.py, openai_compat.py, events.py
bridge/           app, config, registry, runner, sessions, sse, directives, mcp_ask
webui/src/        React panels + App.tsx (ClientIntegrationPanel is the default tab)
cli/              typer CLI: serve, add/list/remove provider, list-models
tools/git-tool/   standalone FastAPI + Vite sub-app
test/             flat pytest suite (610 tests) + tools/git-tool/tests
```

## 4. Storage and external files

| File | Contents |
| --- | --- |
| `.env` | `HOST`/`PORT` only |
| `secrets.json` | Built-in/custom keys, base URL overrides, `tool_keys`; **only key source**, `0600`, gitignored |
| `config.json` | shared `client_models` (`default_model`, `selected`), custom_providers, runtime, image_limits, notifications, detected clients/IDEs, recent_dirs (legacy `model_mappings` only for explicit overrides) |
| `agents.json` | Host/port/token, `allowed_roots`, agent specs; gitignored, template `agents.example.json` |
| `~/.claude/settings.json` | `ANTHROPIC_BASE_URL`, `ANTHROPIC_API_KEY`, managed default `model`, `modelPicker` rows |
| `~/.codex/config.toml` | `model_provider = "key-router"`, provider base URL, managed `model_catalog_json`, optional `model_context_window` |
| `~/.codex/key-router-models.json` | Codex model catalog |
| IDE settings (`~/.config/{Code,VSCodium,Cursor}/User/settings.json`) | per-IDE `claudeCode.disableLoginPrompt` managed by the IDE client integration |
| `.key-router/tools.json` | Personal-tool registry (tracked) |
| `.key-router/runtime.json`, `.key-router/logs/`, `.key-router/data/`, `.key-router/notifications/` | Tool/notification runtime state, logs, data and sounds (gitignored) |

## 5. Key correctness invariants

1. The internal format is Anthropic; convert only at ingress/provider boundaries.
2. Provider-specific hacks (DeepSeek thinking, Gemini `thoughtSignature`, schema quirks) stay in the
   provider adapter, not in `BaseProvider`.
3. `webui/dist` is build output; edit `webui/src` and rebuild.
4. `config.json` is shared state: writers must merge, not replace; custom-provider writes must
   invalidate caches; never store secrets there.
5. `secrets.json` is the only key source; dashboard APIs return only masked previews.
6. `agents.json` is re-read on every request; `allowed_roots` is a security fence for workdirs,
   skills and tools.
7. Tool-call history must preserve `tool_use`/`tool_result` pairing across translations; thinking
   must survive Responses round-trips as `reasoning` items.
8. Upstream SSE and context-length errors keep their code/error shape and are never turned into
   truncation or `api_error`.
9. Parallel OpenAI-compatible tool calls must be merged correctly before reaching upstream.
10. Streaming usage must report real or estimated `input_tokens`/`output_tokens`, never a blind 0.
11. Clients select models directly as `<provider>/<model>`; `client_models` is the source for the
    Claude `modelPicker` and Codex catalog, while legacy `model_mappings` stays in sync for
    family aliases/bridge agents. Changes take effect on the next client session/reload/restart.
12. Notifications fire only for real agent turns that end without a tool call.
13. The bridge must not import `proxy/` or `config/`.
14. Cross-platform is mandatory: avoid POSIX-only paths, signals and shell assumptions; use
    `pathlib`, `os.replace` and guarded `killpg`.

For detailed invariants and recipes, see [AGENTS.md](AGENTS.md).

## 6. Verification

- Backend/unit/integration: `python -m pytest test/ -v` (610 tests; the git tool has its own suite
  in `tools/git-tool/tests/`, collected by root pytest as well).
- Frontend: `cd webui && npm run build` (`tsc -b && vite build`) and `npm run lint` (oxlint).
- Changing a request path: verify stream and non-stream, Anthropic and OpenAI/Responses ingress.
- Changing a provider: verify tools, images, thinking and truncation.
- Changing the bridge: start it, check `/health`, stream one turn, and confirm no orphan processes
  remain after stop/timeout.
