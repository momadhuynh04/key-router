# AGENTS.md — key-router

Authoritative guide for coding agents. Read this **before** exploring the repo; it is
kept in sync with the code so a new session does not have to rediscover the architecture.
`CLAUDE.md` imports this file. The high-level architecture and module map are declared in
[ARCHITECTURE.md](ARCHITECTURE.md); installation and feature setup live in [README.md](README.md).

If something here contradicts the code, trust the code and update this file in the same change.

---

## 1. What this project is

**key-router** is a local FastAPI proxy that lets these clients talk to non-Anthropic
providers (OpenRouter, DeepSeek, Google AI Studio, or any OpenAI/Anthropic-compatible API):

- **Claude Code** (CLI + VS Code/Cursor/VSCodium extension) — Anthropic Messages ingress.
- **Codex CLI** — OpenAI Responses ingress (and Chat Completions as a fallback).
- **OpenAI-compatible clients** — `/v1/chat/completions` and `GET /v1/models`.

A React + Tailwind dashboard (`webui/`) manages client integration, providers, Test lab, personal
tools, skills and settings. The legacy Agent bridge (`bridge/`, `:8083`, `agents.json`) was retired
in 0.1.35.

| Service | Default URL | Entry point | Started by |
| ------- | ----------- | ----------- | ---------- |
| Proxy + dashboard | `http://127.0.0.1:8082` | `proxy/server.py` (`app = create_app()`) | `start.sh` / `start.bat` / `python -m cli.main` / `docker compose up` |
| Vite dev server | `http://localhost:5173` | `webui/` | `dev.sh` / `dev.bat` |

The proxy data path performs **no authentication and spawns nothing**. CLI processes are spawned
only by explicit Test lab runs and personal tools, fenced by `config.json::allowed_roots`.

---

## 2. Commands

```bash
# Setup (Python 3.11.9 — see .python-version)
python -m venv venv
source venv/bin/activate            # Windows: venv\Scripts\activate
pip install -r requirements.txt
cp .env.example .env                # add at least one provider key

# Run
./start.sh                          # production, opens :8082   (Windows: start.bat)
./dev.sh                            # backend :8082 --reload + Vite :5173 (dev.bat)
python -m cli.main                  # same as start.sh
python -m cli serve                 # typer subcommand
uvicorn proxy.server:app --host 127.0.0.1 --port 8082

# Tests — always run the full suite + E2E
python -m pytest test/ -v
npm run e2e                         # Node E2E against fake OpenAI + Anthropic upstreams

# Docker alternative
docker compose up -d --build        # 127.0.0.1:8082 only

# Frontend
cd webui && npm ci
npm run dev                         # Vite
npm run build                       # tsc -b && vite build  -> webui/dist (served by the proxy)
npm run lint                        # oxlint

# Custom provider CLI
python -m cli add-provider --id my --display-name "MyAI" --api openai_compatible \
  --base-url https://api.my.ai/v1 --api-key "sk-..." --model my-model:"My Model"
python -m cli list-providers
python -m cli remove-provider my
python -m cli list-models my
```

WebUI build is required for production: the proxy mounts `webui/dist` at `/`. Without it,
`/` returns a JSON hint. `webui/dist/` is gitignored.

---

## 3. Architecture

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

**The internal wire format is always Anthropic Messages.** Every ingress converts to
`models/anthropic.py` types, and every provider adapter emits Anthropic-shaped responses
and `SSEEvent`s; the ingress then converts back to OpenAI Chat or Responses.

### Two request paths per protocol

`ProviderRouter` picks an adapter per ingress:

- `get_provider_for_anthropic()` — Anthropic-native adapter when available
  (OpenRouter → `/api/v1/messages`, DeepSeek → `/anthropic`, custom `anthropic`).
- `get_provider_for_openai()` / `get_provider()` — OpenAI-compatible adapter
  (`OpenAIBaseProvider`: Chat Completions + local Anthropic↔OpenAI translation).

Provider classes declare `supports_anthropic` / `supports_openai`; `OpenAIBaseProvider`
implements the full translation (tools, images, thinking, SSE).

### Test lab (headless CLI inside the proxy)

```
POST /api/testlab/runs → proxy/testlab.py validates workdir against config.json::allowed_roots
  → proxy/testlab_runner.py builds argv + spawns `claude -p --output-format stream-json`
    (or `codex exec --json`) in a new process group with prompt via stdin
  → JSONL events parsed into steps/checks/artifacts under <workdir>/.key-router-testlab/<run-id>/
  → process tree killed on stop/timeout
```

The workspace safety fence lives in `config/workspace.py` (`config.json::allowed_roots`) and is
shared by Skills, Test lab and personal tools.

---

## 4. Module map

### `proxy/` — HTTP surface and protocol translation

| File | Responsibility |
| ---- | -------------- |
| `app.py` | `create_app()`: CORS, registers routers, catch-all `/v1/*` 404 with request preview, mounts `webui/dist`. |
| `server.py` | Thin `app = create_app()`. **Back-compat shims**: `provider_router`, `_detect_ides`, `_detect_clients`, `_detect_client` are re-exported/delegated so tests can patch `proxy.server.*`. Keep them working. |
| `router.py` | `provider_router` singleton. Resolves custom-provider direct form (`<custom-id>/<model>`) before `ModelMapper`; instantiates the right adapter. Add new built-in providers here. |
| `routers/anthropic.py` | `/v1/messages` (stream + non-stream) and `/v1/messages/count_tokens`. Agentic retry lives inline here. |
| `routers/openai.py` | `/v1/chat/completions` and `GET /v1/models` (OpenAI-compatible clients). |
| `routers/responses.py` | `/v1/responses` — Codex native. Unwraps `tools` / `additional_tools` / `namespace` / `custom:exec` and runs agentic retry. |
| `routers/management.py` | Dashboard API: `/api/models`, `available-models`, client integration (Claude Code, Codex, VS Code/VSCodium/Cursor status + connect/sync), detection endpoints, custom-provider CRUD, recent dirs (`GET`/`POST`), folder picker. Legacy launch endpoints were removed. |
| `routers/skills.py` | `/api/skills*` — list, marketplace search, install, toggle, delete, preview. |
| `routers/settings.py` | `/api/settings*` — keys, base URLs, runtime, notifications, image limits, `allowed_roots`; `/api/allowed-roots` for tools; responses only carry masked previews. |
| `routers/testlab.py` | `/api/testlab*` — headless Claude Code/Codex runs: start, poll, stop, meta. |
| `testlab.py` | Test-run domain: scenario prompt, run registry, artifact + check building. |
| `testlab_runner.py` | Headless CLI argv/spawn/cleanup (process-group kill, timeout, 64 MiB line limit) and Claude JSONL parser for Test lab. |
| `routers/tools.py` | `/api/tools*` — personal tools: list, install/reinstall, setup, start/stop/restart, logs, uninstall, tool credentials (masked). |
| `tools_hub.py` | Tool domain: GitHub tarball install (safe extract), loopback port allocation, process spawn/stop with session token, `tool.json` env mapping. |
| `process_utils.py` | Shared `kill_tree`, zombie-aware `pid_alive`, `reap`, detached `spawn_kwargs`, `tail_file`. |
| `openai_ingress.py` | OpenAI Chat ↔ Anthropic translation, including image parts and OpenAI SSE chunks. |
| `responses_ingress.py` | Responses ↔ Anthropic translation, typed Responses SSE, thinking ↔ `reasoning` items, tool unwrapping (custom tools, namespaces, alias round-trip), text-imitating-tool-call rescue, narration/garbled detection, `response.incomplete` on truncation. **Large, central file — touch carefully.** |
| `server_helpers.py` | Client/IDE detection (`client_installed`, `ide_installed`), safe JSON merge of `~/.claude/settings.json` (managed `modelPicker` + default `model`, no `ANTHROPIC_MODEL`) and IDE `disableLoginPrompt` settings. |
| `errors.py` | Anthropic/OpenAI/Responses error shapes, shared context-length marker detection, upstream error normalization (`ErrorInfo`, `extract_upstream_error`, `responses_failed_payload`). |
| `context_shrink.py` | Pairing-safe escalating shrink of the internal `AnthropicRequest` after a context error (old images → oversized `tool_result` text → oldest turn groups). |
| `context_recovery.py` | Router-level retry wrappers (`call_with_context_recovery`, `stream_with_context_recovery`) used by every ingress/provider on context-length errors. |
| `token_estimate.py` | Dependency-free prompt token estimates used as streaming usage fallback (OpenAI-compatible, Gemini, internal Anthropic request). |
| `retry.py` | `AGENTIC_RETRY_ATTEMPTS = 3` and generic retry helpers (routers currently implement retry inline). |
| `image_utils.py` | Internal image block conversions: data URL / `image_url` / `inlineData`. |
| `image_context.py` | Per-request image budget: counts image blocks (incl. nested in `tool_result`) on the `AnthropicRequest` and prunes the oldest, keeping `keep_recent` and `cache_control`-marked images. Called by all three ingress routers before `translate_request`. Exposes `drop_all_but_newest` for context recovery. |
| `turn_detection.py` | Classifies an `AnthropicRequest` as a real agent turn vs auxiliary requests (Claude Code WebSearch/classifier side queries, compactions) and gates finish-sound notifications. |

### `provider/` — upstream adapters

| File | Responsibility |
| ---- | -------------- |
| `base.py` | `BaseProvider` ABC: `translate_request`, `translate_response`, `stream`, `generate`. Also `anthropic_wire_body()` — serializes native `/v1/messages` bodies, stripping proxy-only extras and defaulting `max_tokens`. |
| `openai_base.py` | Shared Anthropic↔OpenAI Chat translation, tool schema sanitizing, DeepSeek/thinking handling, streaming SSE. Most OpenAI-compatible providers inherit this. |
| `openrouter/adapter.py` | `OpenRouterProvider` (OpenAI base) + `OpenRouterAnthropicProvider` (native `/v1/messages`). |
| `deepseekplatform/adapter.py` | `DeepSeekAnthropicProvider` (native) + `DeepSeekOpenAIProvider`. |
| `googleaistudio/adapter.py` | Gemini `generateContent`/`streamGenerateContent`, tool schema sanitizing, `thoughtSignature` cache. |
| `commandcode/adapter.py` | Built-in `CommandCodeProvider(OpenAIBaseProvider)` (`commandcode` key/base URL); `FALLBACK_MODELS` when `/models` is unavailable. |
| `custom/adapter.py` | `GenericOpenAIProvider` and `GenericAnthropicProvider` for user-defined providers. |
| `CUSTOM_PROVIDER_GUIDE.md` | Guide for adding a provider in code. |

### `config/` — persistence and settings

| File | Responsibility |
| ---- | -------------- |
| `settings.py` | Pydantic settings from `.env` (`host`, `port` only). |
| `image_limits.py` | `config.json::image_limits`: enable, `max_images`, `keep_recent`, `placeholder`, per-route overrides. Read per request. |
| `secrets.py` | `secrets.json` store: built-in/custom API keys, built-in base URL overrides (defaults hardcoded) and `tool_keys` for personal tools; masked previews, atomic `0600` writes. Sole key source; read per provider instantiation for hot reload. |
| `tools.py` | Personal-tool registry: `.key-router/tools.json` (tracked catalog/source) + `.key-router/runtime.json` (gitignored pid/token/port), install/manifest validation (`tool.json`), tool/log paths. Installed code lives in the repo's `tools/<id>/` root (gitignored). |
| `model_map.py` | `ModelMapper` singleton. Exact match → tier keyword → family fallback (`claude`, `codex`) → error. Keeps legacy tier consolidation and stays in sync with `client_models` defaults for old aliases. |
| `client_models.py` | `config.json::client_models`: one shared `default_model` + `selected` direct `provider/model` list for both clients (legacy per-client configs migrate on read); updates legacy `model_mappings` family routes on save. |
| `available_models.py` | Cached provider model lists for `/api/available-models` (`force=true` refreshes); feeds Client integration UI. |
| `custom_providers.py` | Custom provider CRUD in `config.json`, one key per provider ID via `secrets.py`, key masking, `lru_cache` (invalidate after writes). |
| `codex_config.py` | Merges `~/.codex/config.toml` (`wire_api = "responses"`, dummy `env_key`, managed `model_catalog_json`), optionally writes `model_context_window` from `runtime.codex_context_window`, syncs the exposed model catalog, and persists the env var per OS. |
| `codex_models.py` | Generates `~/.codex/key-router-models.json` (`{ "models": [...] }`) from `client_models` exposed direct models (legacy `model_mappings` fallback): each slug is the direct `provider/model`, display name `model (kr-provider)`; cloned metadata/instructions come from `~/.codex/models_cache.json` with a built-in fallback. |
| `notifications.py` | Turn-finish sound: `config.json::notifications` (`enabled`, `sound`), generated loud default WAV + uploaded sounds in `.key-router/notifications/`, cross-platform async playback with 0.75 s debounce (`notify_agent_done`). |

| `provider_migrations.py` | Startup migration: folds a custom provider matching Command Code's base URL into the built-in `commandcode` provider (moves key, repoints routes, removes duplicate). Invoked from `cli/main.py::_serve()`. |
| `skills.py` | Filesystem skills manager for Claude Code/Codex, global/project roots, `.disabled/` toggle, `npx skills@1.7.0 --copy`, workspace fence via `workspace.py`. |
| `workspace.py` | `config.json::allowed_roots` safety fence shared by Skills, Test lab and personal tools; legacy `agents.json` read fallback + startup migration. |
| `recent_dirs.py` | Last 8 project folders in `config.json`, used by the Skills tab project selector. |
| `logging.py` | Shared `key-router` logger. Use `log_warn` / `log_error` / `logger.info`. |

### `models/`

| File | Responsibility |
| ---- | -------------- |
| `anthropic.py` | Internal request/response models (`extra="allow"` on purpose). |
| `openai_compat.py` | Ingress schemas: `OpenAIRequest`, `ResponsesRequest`. |
| `events.py` | `SSEEvent(format())` used by every provider stream. |

### `webui/src/`

No router/libraries beyond React. Tabs live in `App.tsx` (`clients`, `providers`, `testlab`,
`tools`, `skills`, `settings`); panel components are `ClientIntegrationPanel.tsx`, `SkillsPanel.tsx`,
`CustomProvidersPanel.tsx`, `CustomProviderModal.tsx`, `SettingsPanel.tsx`, `TestLabPanel.tsx`,
`ToolsPanel.tsx`. `clientMeta.ts` shares client labels/icons/state; `theme.ts` persists color themes. Data comes from `fetch('/api/...')`; Vite proxies `/api` and `/v1`
to `:8082` in dev. Styling is Tailwind utility classes with custom tokens in `index.css`.

### `tools/` — personal tool sub-apps

`tools/git-tool/` is a standalone FastAPI + Vite app (own `requirements.txt`, own `webui/`) published
from its own GitHub repo. It reads `tool.json` from its root, gets `GITHUB_TOKEN` /
`KEY_ROUTER_URL` / `KEY_ROUTER_TOOL_TOKEN` / `KEY_ROUTER_TOOL_DATA` from the environment, and
validates the session token on `/api/*`. It must not import anything from `proxy/` or `config/`.

Its repo discovery (`git_tool/discovery.py`) treats the token as the source of truth: it lists
GitHub repos by affiliation (`owner` / `collaborator` / `organization_member`, 100/page, 5-page cap)
and only then scans the `allowed_roots` from `GET /api/allowed-roots` (depth 3, prunes
`node_modules`/venv/dist, 20k dirs / 20s) to mark which of those have a local clone. Clones the token
cannot reach stay hidden; with no token (or an empty result) the list falls back to the local scan.
`meta.source` says which mode produced the list. Results, pins and recent repos are cached in
`KEY_ROUTER_TOOL_DATA/state.json`.

Write operations run the user's collaborator loop through `/api/workflow/start`, `/api/workflow/sync`,
`/api/commit` and `/api/push`. Both step endpoints return `{ok, steps[]}` with one entry per git
command so the UI can show where a run stopped. Network commands (`pull`, `push`) authenticate with
the tool's GitHub token via `GIT_CONFIG_COUNT`/`GIT_CONFIG_KEY_0`/`GIT_CONFIG_VALUE_0` env vars plus
`GIT_TERMINAL_PROMPT=0` — never on the command line and never written to config.

Discussions use the GitHub GraphQL endpoint (`POST /graphql`), exposed as `/api/discussions`;
GraphQL errors are surfaced as `GitHubError` text so the UI can show "discussions unavailable"
instead of an empty list. Panel data is keyed by a `dataVersion` counter in the app: the header
**Sync** button runs `git fetch` and bumps it, and every panel includes it in its load effect.

### `cli/` and scripts

`cli/main.py` is a typer app (`serve`, `add-provider`, `list-providers`,
`remove-provider`, `list-models`). No args → serves. `start.*`/`dev.*`/`detect-ide.*` are
thin platform wrappers.

### `test/`

Flat pytest suite (494 tests). `test/conftest.py` isolates `runtime`, workspace `allowed_roots`,
the real `~/.codex/config.toml` / `~/.claude/settings.json` paths, and silences turn-finish
sound playback; keep tests platform-portable (CI runs Ubuntu + Windows). Typical pattern:
`TestClient(proxy.server.app)` plus `patch('proxy.server.provider_router.get_provider')` /
`AsyncMock` providers. E2E tests live in `e2e/` (`npm run e2e`). Personal tool suites live in
`tools/git-tool/tests/`; their `conftest.py` puts the package on `sys.path`.

---

## 5. Key invariants and gotchas

1. **Internal format is Anthropic.** Do not leak OpenAI shapes into provider adapters or
   Anthropic shapes into client responses; convert at the ingress boundary.
2. **Provider-specific hacks stay in that provider.** E.g. DeepSeek thinking, Gemini
   `thoughtSignature`, Cohere schema quirks. Do not push them into `BaseProvider`.
3. **`webui/dist` is generated.** Never edit it; edit `webui/src` and rebuild.
4. **`config.json` is shared state.** Writers (model map, custom providers, recent dirs,
   IDE detection) must merge, not replace, and custom-provider writes must call
   `invalidate_custom_providers_cache()`. Keep the file pretty-printed, no secrets.
5. **`secrets.json` is the only key source.** Built-in keys are keyed by provider (`openrouter`,
   `deepseek`, `google`), custom keys by provider ID. `.env` only holds `HOST`/`PORT`; `api_key_env`
   in `config.json` is obsolete and ignored. Dashboard responses only carry `has_key`/masked previews.
   `secrets.json` is gitignored and written atomically with `0600`.
6. **`config.json::allowed_roots` is the workspace fence** (Settings → Allowed roots, shared by
   Skills, Test lab and personal tools). Legacy `agents.json::allowed_roots` is read as fallback
   and migrated once by `config.workspace.migrate_legacy_agents_config()`.
7. **`allowed_roots` is a security fence.** `config/workspace.py::resolve_fenced_path()` and
   project-scoped skills resolve symlinks and reject paths outside the roots.
8. **Headless runs auto-deny prompts.** `proxy/testlab_runner.py::claude_argv` always passes
   `--permission-prompts none`; never wait for a human permission prompt.
9. **Prompt goes through stdin, not argv.** `--tools`, `--add-dir`, `--allowedTools` are
   variadic and would swallow a trailing prompt. `claude_stdin()` keeps the prompt on stdin.
10. **Every Test lab run is its own process group.** Kill the tree on timeout/stop; never leave
    orphaned CLI processes editing files.
11. **Agentic retry is deliberate.** On `/v1/messages` and `/v1/responses`, with tools
    offered, a premature/truncated/empty/narrating/garbled reply is retried (max 3) with
    `AGENTIC_NUDGE` and a bumped `max_tokens`. `/v1/chat/completions` does **not** retry.
    Changes here affect every client — test stream and non-stream. Claude Code's
    autocompact turn (`Respond with TEXT ONLY…`) is detected and streamed through with no
    retry — retrying a 4 MB summary starves the client. Because
    a retried turn is buffered, the buffered paths emit `event: ping` every 15 s so the
    client's stream-stall watchdog does not abort a slow generation.
12. **OpenAI ingress must keep tool-call pairing.** Anthropic history can hold a tool call
    with no result (interrupted turn) or carry user text before the `tool_result`, both of
    which OpenAI rejects with "insufficient tool messages following tool_calls message".
    `openai_base._repair_tool_call_pairing` fills missing results and drops orphans; user
    text and images always follow the `tool` messages. Images inside a `tool_result` are
    forwarded as a follow-up user message (function tool messages are text-only).
13. **The legacy Agent bridge is retired.** Do not reintroduce `bridge/`, `/api/bridge/*`, `/api/agents*`, `agents.json` agent specs, or the Agents tab.
14. **Docker publishes only `127.0.0.1:8082`.** The proxy has no authentication; keep the host binding localhost unless the user adds their own auth/reverse proxy.
15. **Tests patch `proxy.server.*`.** Keep the re-export/delegation shims in
    `proxy/server.py` and `proxy/server_helpers.py` usage intact.
16. **Cross-platform is mandatory.** CI runs Ubuntu **and Windows**; avoid POSIX-only
    paths, signals, and shell assumptions. Use `pathlib`, `os.replace`, guarded `killpg`.
17. **Do not edit `venv/`, `webui/node_modules/`, `projects/`, `backup/`, `.env`,
    `secrets.json`, or `__pycache__/`.**
18. **The proxy prunes historical images.** `proxy/image_context.py::prune()` runs on the
    `AnthropicRequest` in all three ingress routers, after conversion and before
    `translate_request` — the only provider-agnostic seam. It replaces the oldest image blocks
    with a text placeholder (or drops them), never removes messages, never touches
    `tool_use`/`tool_result` pairing, always keeps the newest `keep_recent` images, and prunes
    `cache_control`-marked images last. Limits live in `config.json::image_limits`
    (`enable`, `max_images`, `keep_recent`, `placeholder`, `max_bytes`, per-route `routes`) and
    are read per request. `max_bytes` caps the total image payload so a request cannot exceed an
    upstream's body limit (e.g. 32 MB) before the image-count cap is reached. A one-off prune on
    a retried turn is fine (the object is mutated once), but never call it twice on the same
    request.
20. **Test lab runs headless inside the proxy.** It uses `proxy/testlab_runner.py` (no bridge
    process). Scenarios are `quick-check` (image, HTML, OS/languages, Markdown review) and
    `image-pruning` (the agent reports the image limits from `/api/settings`; the run records
    `image_prune` for the delta and is judged against it). Workdirs are fenced by
    `config.json::allowed_roots`; artifacts go to `<workdir>/.key-router-testlab/<run-id>/`; only
    one run is active at a time. A model written as `<builtin|custom-provider>/<model>` resolves
    **directly**, bypassing `config.json` routes, on every ingress. Codex gets
    `--skip-git-repo-check` and `-i <path>` for images; Claude gets image blocks through stdin
    (`--input-format stream-json`).
21. **Reasoning must survive Responses round-trips.** Anthropic `thinking` blocks become
    Responses `reasoning` items (never assistant text); Codex echoes them back and
    `responses_to_anthropic` re-attaches them to the `tool_use` message. DeepSeek `/anthropic`
    rejects tool turns whose thinking was dropped (`content[].thinking ... must be passed back`).
20. **Personal tools run as separate loopback processes.**Install goes to the repo's `tools/<id>/`
    root (gitignored). `.key-router/tools.json` is **tracked** (catalog + source repo); runtime
    (`runtime.json`), logs and data are gitignored. A tool's
    credentials live in `secrets.json::tool_keys`, declared by `tool.json` (`"ENV": "tool:<name>"`).
    They are configured **in the tool's own UI** and read/written through
    `/api/tools/<id>/credentials/<name>`, which only accepts that tool's per-start `X-Tool-Token`.
    The registry records the source repo (local installs infer it from the git remote), so a deleted
    install folder can be restored through `POST /api/tools/<id>/reinstall`.
    Tools bind `127.0.0.1` and validate the same token on `/api/*`. `"ENV": "tool:data"` resolves to
    `.key-router/data/<id>/` (created on start) for persistent tool state. Stop must kill the process
    group **and** reap it — a stopped child is a zombie, and `kill(pid, 0)` still succeeds for zombies
    (handled in `proxy/process_utils.py`).
21. **No built-in web search.** key-router does not inject or intercept search tools; MCP servers
    and client tools pass through as normal tools. Claude Code's own `WebSearch` side query (if
    enabled by the client) is treated as an auxiliary request by `turn_detection.py` and never
    triggers a finish notification.
23. **Clients choose direct `provider/model` ids from one shared pool.** `config.json::client_models`
    holds a shared `default_model` + `selected` list used by both Claude Code and Codex;
    `Client integration` UI (dashboard) manages it via `/api/client-integration`,
    `/api/available-models` (cached, `?force=true` refreshes) and per-client connect/sync/remove
    endpoints. `Connect clients` always reports both CLI clients plus VS Code, VSCodium and Cursor
    with `installed` / `configured` status from `/api/client-integration` (`ides` map). Uninstalled
    clients show **Not installed** and the connect API rejects them with HTTP 400; IDE connect
    writes only `claudeCode.disableLoginPrompt` in that editor's User settings and has its own
    remove endpoint target. `client_models.save_shared_config` updates legacy `model_mappings` for
    both CLI clients so family aliases keep working. Claude sync writes
    `modelPicker` rows (no `ANTHROPIC_MODEL`) plus a managed default `model`; Codex sync writes
    direct-slug catalog entries and sets `model` when missing/legacy. Clients pick up changes on
    the next session/reload/restart; there is no live push into a running client.
23. **Runtime settings live in `config.json::runtime`.** `stream_mode` (`"retry"` | `"stream"`),
    the request rate limit (`rate_limit_rpm`, `rate_limit_max_wait_sec`) and
    `codex_context_window` (0 = leave Codex's own value) are read per request, so the Settings
    tab applies without a restart. `codex_context_window` is synced into
    `~/.codex/config.toml::model_context_window` and the generated Codex catalog (on Codex setup and on
    save). `"stream"` forwards the upstream stream with no agentic retry (compaction always
    streams through). `proxy/rate_limit.py` wraps the provider at every ingress, so retries and
    nested provider calls count against the minute window; a call waiting longer than the max
    wait fails with 429.
23. **Uninstall restores the client's own account.** `DELETE /api/settings/integrations/{claude-code|codex|vscode|vscodium|cursor}`
    removes only what key-router wrote: `~/.claude/settings.json::env` entries whose base URL is
    still the proxy, a managed `ANTHROPIC_MODEL` value, managed `modelPicker` rows and a managed
    default `model`; IDE targets remove that editor's managed `claudeCode.disableLoginPrompt` only
    (Claude Code uninstall leaves IDE integrations independent); and in
    `~/.codex/config.toml` the `model_provider = "key-router"` line,
    `[model_providers.key-router]` table, a `model_context_window` that still equals the
    managed `runtime.codex_context_window`, a managed direct `model`, and a `model_catalog_json`
    pointing at key-router's generated catalog (plus that file), then deletes the persisted
    `KEY_ROUTER_API_KEY` (environment.d / reg / launchctl). A user's own credentials and unrelated
    config keys are never touched.
24. **An upstream error inside an SSE stream is an error, not truncation.** OpenAI-compatible
    and Anthropic-native providers can answer HTTP 200 and then emit `{"error": {...}}` (or
    nothing at all). `openai_base.stream` and `iter_anthropic_sse_lines` raise
    `RuntimeError("Upstream error: …")` for both cases; streaming passthrough routers peek the
    first event via `peek_stream()` so pre-stream errors return the real HTTP 4xx/429/5xx JSON
    instead of HTTP 200 SSE, while mid-stream errors are emitted as `event: error` /
    `response.failed`. Never map them to `stop_reason="max_tokens"`, or Claude Code thinks its
    output-token limit was hit and auto-resumes until it prints a misleading "128000 output
    token maximum" error.
25. **Streaming usage must never report `0` token input.** Codex/Claude Code decide when to
    auto-compact from `usage.input_tokens`. OpenAI-compatible and Gemini streams send
    `stream_options.include_usage` (dropping it and retrying once if a gateway rejects it),
    report real/estimated `input_tokens` (plus `cache_read_input_tokens` / `reasoning_tokens`)
    in `message_delta`, and delay `message_start` until HTTP status and the first real chunk are
    known so an immediate in-stream error can still be recovered before any event is emitted.
    Responses `response.completed.usage` must keep `input_tokens`/`output_tokens`/`total_tokens`
    (Codex requires all three) and fill the details objects.
26. **Context-length errors keep their code and shrink before surfacing.** `proxy/errors.py`
    detects OpenAI/Anthropic/Gemini wording and normalizes the error to
    `code: "context_length_exceeded"` (`response.failed` SSE or HTTP 400 JSON; Responses also sets
    `type: "invalid_request_error"`, `param: "input"`). Codex only auto-compacts/retries on that
    code — never rewrite it to `api_error`. Routers retry via `context_recovery` /
    `context_shrink` (safe for `tool_use`/`tool_result` pairing) and must not apply the agentic
    `AGENTIC_NUDGE` retry to a context overflow. Anthropic-native and Gemini adapters get the
    same recovery through the router wrappers; `anthropic_wire_body()` strips proxy-only extras
    (`tool_meta`, `reasoning_effort`, `parallel_tool_calls`, `response_format`)
    and supplies a default `max_tokens` because Codex omits `max_output_tokens`.
27. **Codex `custom exec` stays `exec_command` on the wire.** Code mode declares `custom exec`
    (freeform JS); the proxy exposes it to upstreams as the `exec_command` function and must emit
    the reply as a **bare** `function_call` named `exec_command` (no namespace). Mapping it back
    to `exec` triggers Codex's `tool exec invoked with incompatible payload` and the synthetic
    `aborted` tool output; other `custom` tools (`apply_patch`) round-trip as `custom_tool_call`.
    Function-call `arguments` must always be valid JSON (truncated streams fall back to `{}`).
28. **Turn-finish sounds mark a finished client turn, not each model call.** Routers call
    `config.notifications.notify_agent_done(source)` only when `turn_detection.should_notify()`
    says the request is a real agent turn (at least one non-web tool, not a Claude Code side
    query/auto-mode classifier/title helper, not a compaction) *and* the response ends without
    any tool call: `/v1/responses` has no `function_call`/`custom_tool_call`/`*_call` item and
    `status == "completed"`; `/v1/messages` has no `tool_use` block, is not truncated;
    `/v1/chat/completions` has no `tool_calls`. Playback is async and debounced (0.75 s); the
    default chime is generated under `.key-router/notifications/default.wav`, uploads live
    beside it (gitignored), and settings live in `config.json::notifications`. `test/conftest.py`
    silences playback so tests never spawn audio players or write real sound files.
29. **Command Code is a built-in provider.** `provider/commandcode/adapter.py` reads
    `secrets.json::keys.commandcode` / `BUILTIN_BASE_URLS["commandcode"]`, and direct/mapped model
    ids keep slashes after `commandcode/` (`commandcode/deepseek/deepseek-v4.1-flash`).
    `config/provider_migrations.py::migrate_commandcode_custom_provider()` runs from
    `cli/main.py::_serve()` — do not move it into `create_app()`, because every test suite builds
    the app and would mutate the developer's real config/secrets. The migration copies the key to
    the built-in slot, repoints `model_mappings`, and removes the duplicate custom provider/key;
    `nvidia-nim` and other custom providers stay untouched.

30. **Codex model display comes from the managed catalog, not the wire response.** Codex ignores
    `response.model` and the `openai-model` header; a mismatched header triggers its hardcoded
    "high-risk cyber activity" reroute warning. key-router generates
    `~/.codex/key-router-models.json` (`config/codex_models.py`) from the client's exposed direct
    models and sets `model_catalog_json` in `~/.codex/config.toml`; each slug is the direct
    `provider/model`, displayed as `model (kr-provider)`. Catalog entries clone `model_messages` /
    tool metadata from `~/.codex/models_cache.json` (fallback template on a fresh install), while
    forcing standard non-proprietary Codex mode (`tool_mode: null`, `use_responses_lite: false`,
    `prefer_websockets: false`, `supports_search_tool: false`, `shell_type: "unified_exec"`,
    `apply_patch_tool_type: "freeform"`) so Codex sends native top-level tools (`exec_command`,
    `write_stdin`, `apply_patch`, `view_image`) instead of proprietary `code_mode_only`. Refresh
    it on Client integration save/sync, Codex setup, context-window save and proxy startup;
    uninstall removes the key/file only when it still points at key-router's catalog (and drops a
    managed direct `model`).

31. **Claude Code model picker uses direct model ids, not a pinned env model.** `server_helpers`
    writes one managed `modelPicker` row per exposed model (label from `route_display_name`,
    `behavesAs` from target family or `claude-sonnet-4-6`, description prefix
    `key-router model '`) and a managed default `model`, while removing a managed
    `ANTHROPIC_MODEL` env override so `/model` selection actually works. User permissions,
    `modelSettings` and custom picker rows are preserved. Tests prove arbitrary direct ids are
    sent in the request; changes apply on the next Claude Code session/reload/restart. Uninstall
    removes only managed rows, env entries and a managed default `model`.

---

## 6. Configuration and state

### `.env` (never commit; template in `.env.example`)

| Variable | Purpose |
| -------- | ------- |
| `HOST` / `PORT` | default `127.0.0.1` / `8082` |

No keys or base URLs live here. Manage them in the dashboard **Settings** tab (stored in `secrets.json`).

### `secrets.json` (gitignored, dashboard-managed, `0600`)

```json
{
  "keys": {"openrouter": "...", "deepseek": "...", "google": "...", "commandcode": "..."},
  "custom_keys": {"<provider-id>": "..."},
  "base_urls": {"openrouter": "...", "deepseek_anthropic": "...", "deepseek_openai": "...", "google": "...", "commandcode": "..."},
  "tool_keys": {"github": "..."}
}
```

Never return raw values from an API. There is no environment/`.env` fallback for keys: `secrets.json`
is authoritative. Base URLs use the hardcoded default unless overridden here. Providers read this file
on every instantiation, so Settings changes apply without a restart.

### `config.json` (git-tracked, edited by dashboard)

```json
{
  "client_models": {
    "default_model": "<provider>/<model>",
    "selected": ["<provider>/<model>"]
  },
  "custom_providers": {"<id>": {"provider_api": "openai_compatible|anthropic", "...": "..."}},
  "runtime": {"stream_mode": "retry", "rate_limit_rpm": 0, "rate_limit_max_wait_sec": 120, "codex_context_window": 0},
  "image_limits": {"enable": true, "max_images": 100, "keep_recent": 1, "placeholder": true, "max_bytes": 28000000, "routes": {}},
  "notifications": {"enabled": true, "sound": "default"},
  "allowed_roots": ["/absolute/project/folder"],
  "detected": {"clients": {"claude": {}, "codex": {}}, "ides": {}},
  "recent_dirs": []
}
```

`config/store.py` owns atomic writes, canonical key order, and startup migration (`migrate_config_file()`). `config/workspace.py` owns `allowed_roots` (fence for Skills/Test lab/tools).
`client_models.default_model` is the single source of truth; `ModelMapper` derives `claude` / `codex`
family fallbacks from it automatically, so `model_mappings` is only persisted when explicit custom
model overrides exist. Legacy `ide_detected` and `codex_cli_detected` migrate into `detected.{clients, ides}`.

### Files written outside the repo

`~/.claude/settings.json` (`ANTHROPIC_BASE_URL`, `ANTHROPIC_API_KEY`, managed default `model` +
`modelPicker` rows),
`~/.codex/config.toml` (`model_provider = "key-router"`, managed `model_catalog_json`, optional
`model_context_window`, managed direct `model`), `~/.codex/key-router-models.json` (generated model catalog),
IDE `User/settings.json` (`claudeCode.disableLoginPrompt`),
`~/.config/environment.d/key-router.conf` / `setx` / `launchctl` for `KEY_ROUTER_API_KEY`,
and for personal tools: `.key-router/tools.json` (tracked registry, `0600`),
`.key-router/runtime.json` (gitignored pid/token/port), `.key-router/logs/<id>.log` (start/setup
output), `.key-router/data/<id>/` (per-tool state, e.g. the Git tool's `state.json`),
`.key-router/notifications/` (generated default chime + uploaded custom sounds, gitignored).
Installed tool code lives in the repo's `tools/<id>/`.

---

## 7. Coding conventions

- **Simple, readable, modular.** Prefer the smallest change that is correct; no speculative
  abstractions, flags, or compatibility shims.
- **DRY, composition over copy-paste.** Shared logic goes in a shared base/utility
  (`provider/openai_base.py`, `proxy/image_utils.py`), never "provider A imports provider B".
- **Encapsulation.** Use accessors (`set_mapping`, `set_pending`, `set_session_id`) instead
  of mutating internal `_state` from outside.
- **No new `# type: ignore` / `# ty: ignore`.** Fix the type. Existing ones are legacy.
- **No dead code or hardcoded provider names.** Use settings/config where a value exists.
- **Backward compatibility on moves.** Re-export from the old location so existing imports
  and tests keep working.
- **Comments/docstrings explain *why*.** Existing modules document non-obvious protocol or
  security decisions; preserve that style. Do not narrate obvious code.
- **Frontend:** React 19 function components + hooks, Tailwind classes, no new runtime
  dependencies unless required. Keep `App.tsx` as the shell and put panels in their own file.
- **Git:** conventional commits with a scope, e.g. `feat(testlab): ...`, `fix(proxy): ...`.

---

## 8. Verification / definition of done

Before calling a change done:

1. `python -m pytest test/ -v` — all pass (no skipped-by-platform surprises).
2. If `webui/src` changed: `cd webui && npm run build` (runs `tsc -b`) and `npm run lint`.
3. If a request path changed: verify both **stream** and **non-stream**, and both
   Anthropic (`/v1/messages`) and OpenAI/Responses ingress when relevant.
4. If a provider changed: test against its real endpoint or a mocked adapter; check tools,
   images, thinking and truncation.
5. Run `npm run e2e` for ingress/provider/SSE changes (fake OpenAI + Anthropic upstreams).
6. If Docker files changed: `docker compose config` and build/run against `/api/health`.
7. If files moved: re-exports added; imports and tests still resolve.
8. Update `README.md` / `CHANGELOG.md` / this file when behavior or structure changes.

---

## 9. Recipes

**Add a provider (code):** read `provider/CUSTOM_PROVIDER_GUIDE.md`. Inherit
`OpenAIBaseProvider` (OpenAI-compatible) or `BaseProvider` (native protocol), implement
`translate_request`/`translate_response`/`stream`/`generate`, then register it in
`proxy/router.py` and add a test in `test/`.

**Add a management endpoint:** put it in `proxy/routers/management.py` (or a new router),
register the router in `proxy/app.py`, and expose it from `webui/src/App.tsx`.

**Change Test lab CLI flag handling:** only in `proxy/testlab_runner.py`; update
`test/test_testlab_runner.py` and `test/test_testlab.py`.

**Change the workspace fence:** edit `config/workspace.py` and keep Settings → Allowed roots,
`proxy/testlab.py`, `config/skills.py` and `tools/git-tool` on `/api/allowed-roots`.

**Add a personal tool:** create a repo with `tool.json` (`id`, `name`, `start`, optional `setup`,
`health`, `default_port`, `env`), a `/health` endpoint, and bind `127.0.0.1`. Publish it and install
by `owner/repo` (or register a local folder). If the tool needs a credential, declare
`"ENV_VAR": "tool:<name>"` and add the name/label in `proxy/tools_hub.py::TOOL_KEY_LABELS`. The
tool's own Settings UI saves it via `PUT /api/tools/<id>/credentials/<name>` with its `X-Tool-Token`
(see `tools/git-tool/git_tool/keyrouter.py`); key-router keeps it in `secrets.json::tool_keys` and
returns only masked previews to the dashboard. For persistent state, declare
`"TOOL_DATA": "tool:data"`; the hub creates `.key-router/data/<id>/` and passes it.
Do not import `proxy/` or `config/` from a tool.

**Bump the version (single source of truth is `APP_VERSION`):**
`webui/src/App.tsx` → `webui/package.json` + `webui/package-lock.json` (both top-level
`version` fields) → any `v0.1.x` references → new section in `CHANGELOG.md` (Keep a Changelog,
dated `YYYY-MM-DD`, Added/Fixed/Changed/Tested with).

---

## 10. Symptom → where to look

| Symptom | Look at |
| ------- | ------- |
| `No mapping found for model ...` | `config/model_map.py::resolve`, `config.json::model_mappings` |
| 400 on multi-turn tool calls / thinking | `provider/openai_base.py`, `provider/deepseekplatform/adapter.py` |
| 400 `Unsupported parameter(s): extra_body` | `provider/openai_base.py` — `extra_body` is a LiteLLM SDK field, never a JSON body key |
| Gemini empty response / 400 on tools | `provider/googleaistudio/adapter.py` (schema sanitizing, `thoughtSignature`) |
| Test lab run fails immediately | `proxy/testlab.py` (CLI in `PATH`, `allowed_roots` fence, image base64/size), `proxy/testlab_runner.py` flags |
| Tool will not start / stays "starting" | `proxy/tools_hub.py` (manifest `start`/`health`, port, env), `.key-router/logs/<id>.log` |
| Tool iframe shows 401 | session token mismatch — restart the tool; check `KEY_ROUTER_TOOL_TOKEN` handling in the tool |
| Codex "narrates" instead of running tools | `proxy/responses_ingress.py` (`looks_like_action_narration`, `_extract_text_tool_calls`), `proxy/routers/responses.py` |
| Codex keeps hitting `context_length_exceeded` / never auto-compacts | streaming usage (`provider/openai_base.py`, `provider/googleaistudio/adapter.py`, `proxy/responses_ingress.py`), error code (`proxy/errors.py`, `proxy/routers/responses.py`), `proxy/context_recovery.py`, `runtime.codex_context_window` |
| No finish sound after Codex / Claude Code replies | `config/notifications.py`, router hooks in `proxy/routers/{anthropic,responses,openai}.py`, `config.json::notifications` |
| Codex picker missing/wrong exposed models | `config/codex_models.py`, `config/codex_config.py::sync_codex_model_catalog`, `config.json::client_models`, `~/.codex/key-router-models.json` (`model_catalog_json`), restart/new session after Client integration changes |
| Claude Code picker missing/wrong exposed models | `proxy/server_helpers.py` (`sync_claude_model_display`, `modelPicker`, managed default `model`), `config.json::client_models`, restart/new session after Client integration changes |
| Command Code still on a custom provider / duplicate after upgrade | `config/provider_migrations.py` (runs from `cli/main.py::_serve()`), restart via `start.sh` |
| Custom Codex tool (`apply_patch`) / namespaced tool lost | `proxy/responses_ingress.py` (`_flatten_tools`, `_build_tool_output_item`, `_tool_meta_for`) |
| `Invalid discriminator value ... at messages.N.role` | `proxy/routers/anthropic.py::_fold_system_messages` (Claude Code sends `role: "system"` messages) |
| `Invalid input at thinking` | `proxy/routers/anthropic.py::_strip_thinking_display` (Claude Code sends `thinking.display`) |
| `content[].thinking ... must be passed back` | `proxy/responses_ingress.py` (thinking ↔ Responses `reasoning` items; attach to `tool_use`) |
| Truncated stream / max_tokens retry loops | `proxy/routers/anthropic.py`, `proxy/retry.py`, `_map_finish_reason` in adapters |
| Images dropped | `proxy/image_utils.py`, `proxy/*_ingress.py` |
| IDE shows Not installed / cannot connect | `proxy/server_helpers.py::ide_installed`, `/api/client-integration` `ides` status, Connect clients UI |
| Skills install fails | `config/skills.py` (`npx skills`, Node ≥ 22.20), `config/workspace.py::allowed_roots` |
| Dashboard blank | build `webui/dist`; check `proxy/app.py` static mount |
