# key-router

Local FastAPI proxy that lets Claude Code and Codex use OpenRouter, DeepSeek, Google AI Studio,
Command Code, or any OpenAI/Anthropic-compatible API — with full tool fidelity, thinking mode and
streaming. A React + Tailwind dashboard manages routes, providers, test runs, launchers, agents,
tools and skills.

**Docs:** [Architecture](ARCHITECTURE.md) · [CHANGELOG](CHANGELOG.md) · [Agent guide](AGENTS.md) · [License](LICENSE)

## Features

- **Claude Code + Codex**: `POST /v1/messages`, `POST /v1/chat/completions`, `POST /v1/responses`.
- **Multi-provider routing**: OpenRouter, DeepSeek, Google AI Studio, built-in Command Code and
  custom OpenAI/Anthropic providers. Direct addressing via `<provider>/<model>` bypasses routes.
- **Client model names**: Codex uses a generated `~/.codex/key-router-models.json` catalog;
  Claude Code uses a managed `modelPicker` row + `ANTHROPIC_MODEL=kr-claude`.
- **Thinking + streaming**: DeepSeek `reasoning_content` and Gemini `thoughtSignature` fixes;
  Anthropic/OpenAI/Responses SSE; agentic retry and context recovery.
- **Image context limit**: prunes old images by `max_images`/`max_bytes`, keeping recent and
  `cache_control`-marked images.
- **Built-in web search**: Bing RSS with Bing HTML fallback (no SearXNG, no API key), a `web_search`
  tool on both ingresses, `allowed_domains`/`blocked_domains`, works in both stream modes; Claude
  Code's `WebSearch` side query is answered directly.
- **Notifications**: finish chime only for real agent turns ending without a tool call; ignores
  classifiers, side queries, helpers and compactions. Upload custom sounds in Settings.
- **Custom providers, Test lab, Tools hub, Agent bridge (Open WebUI), Skills manager**.
- **Cross-platform**: Linux / macOS / Windows; `start` / `dev` scripts handle venv, terminal and paths.

## Requirements

- **Python 3.11+** (tested with 3.14.6)
- **Node.js 18+**; **22.20+** for the Skills marketplace
- **Claude Code CLI** (`npm install -g @anthropic-ai/claude-code`) — required even when using the
  VS Code extension; **Codex** optional (`npm install -g @openai/codex`)
- API key for at least one provider (OpenRouter / DeepSeek / Google AI Studio / Command Code)

## Installation

```bash
git clone https://github.com/momadhuynh04/key-router.git
cd key-router

python -m venv venv
# Windows: venv\Scripts\activate
# Linux/macOS: source venv/bin/activate
pip install -r requirements.txt

cp .env.example .env   # HOST/PORT only; add API keys in the dashboard Settings tab
```

**Build the WebUI:**

```bash
cd webui && npm install && npm run build && cd ..
```

**Run (production):**

- Linux/macOS: `./start.sh` (or double-click it)
- Windows: `start.bat`
- Open **http://127.0.0.1:8082**

The script activates the venv, runs `python -m cli.main`, waits for `:8082`, and opens the browser.
It works from any working directory. Manual alternatives:
`uvicorn proxy.server:app --host 127.0.0.1 --port 8082` or `python -m cli serve`.

**Development** (hot-reload backend :8082 + Vite :5173): `./dev.sh` or `dev.bat`.

Verify the CLIs:

```bash
claude --version
codex --version   # optional
```

> The VS Code `Anthropic Claude Code` extension requires the native `claude` binary in `PATH`.

## Configuration

### 1. API keys and base URLs

Open **Settings**:

- **Provider API keys** for OpenRouter, DeepSeek, Google AI Studio, Command Code and custom
  providers. Keys are stored in `secrets.json` (gitignored, `0600`); the dashboard only sees masked
  previews.
- **Base URLs** override the built-in defaults; **Reset** restores them.
- Changes apply on the next request — no restart.

`secrets.json` is the only key source; `.env` only contains `HOST`/`PORT`.

### 2. Model routing

**Model routing** tab → choose the `Claude / Codex` route (or a model override) → Target provider →
Target model → **Save route**. `claude`/`codex` are family routes; exact model keys override them.

Address a provider directly with `<provider>/<model>`, for example
`commandcode/deepseek/deepseek-v4.1-flash` or `deepseekplatform/deepseek-v4.1-flash`.

### 3. Custom providers

WebUI **Providers → + Add provider** (ID, base URL, `OpenAI Compatible`/`Anthropic` protocol, key,
models), or CLI:

```bash
python -m cli add-provider --id my --display-name "MyAI" --api openai_compatible \
  --base-url https://api.my.ai/v1 --api-key "sk-..." --model my-model:"My Model"
python -m cli list-providers
python -m cli remove-provider my
python -m cli list-models my
```

### 4. Web search

Built-in and zero-config:

- Backend: Bing RSS with Bing HTML fallback.
- Tool exposed to models: `web_search` (aliases: `web_search_xng`, `websearch`, `WebSearch`).
- **Settings → Web search → Test** runs a real probe and shows backend/latency/results.
- Works in both **Buffered + retry** and **Stream through**; non-search turns still stream token by token.

### 5. Notifications

**Settings → Notifications**: enable/disable, pick the default sound or upload
`wav/mp3/ogg/flac` (max 2 MiB), and **Play test**. The chime only fires when a real agent turn
finishes with no tool call.

### 6. Runtime

**Settings → Runtime**:

- **Stream mode**: `Buffered + retry` (default, retries a stalled reply) or `Stream through`
  (immediate streaming, no retry).
- **Rate limit**: requests per minute and max wait; over the wait limit returns 429.
- **Codex context window**: writes `model_context_window` into `~/.codex/config.toml` so Codex
  auto-compacts at the right threshold.

### 7. Test lab

**Test lab** runs one headless agent turn (Claude Code or Codex) inside an
`agents.json::allowed_roots` folder, optionally with an image. Scenarios:

- `quick-check`: image understanding, HTML/Markdown artifacts, OS/languages, shell command budget.
- `web-search`: the agent must call `web_search` and cite source URLs.
- `image-pruning`: reads image limits and reports pruning results.

The model field accepts `provider/model` to bypass routing. Artifacts go to
`<workdir>/.key-router-testlab/<run-id>/`.

### 8. Personal tools

**Tools** installs small apps from GitHub or a local folder. Each tool is a repo with `tool.json`
(`id`, `name`, `start`, `health`, `default_port`, `env`), runs on a loopback port and opens in an
iframe inside the dashboard. Credentials are entered in the tool's own Settings, stored in
`secrets.json::tool_keys`, and exposed through a session-token-protected endpoint (`X-Tool-Token`).

Bundled sample: `tools/git-tool/` (branches, PRs/issues, commit/push workflow, discussions, repo discovery).

### 9. Agent bridge (Open WebUI)

`agent-bridge` is a separate `:8083` service that runs Claude Code as a real agent from a chat UI:

1. **Agents → Start bridge**.
2. Add an agent (CLI, model, workdir, permission, effort, tools). `workdir` must be inside
   `allowed_roots`.
3. Open WebUI: **Settings → Connections → OpenAI API**, URL `http://127.0.0.1:8083/v1`, key = the
   dashboard token.
4. Set `ENABLE_FORWARD_USER_INFO_HEADERS=True` before starting Open WebUI so chats get separate sessions.

Open WebUI sees only the `key-router-agents` model. In-chat commands:

| Command | Effect |
| --- | --- |
| `/agents` | List configured agents |
| `/start <id>` | Bind an agent to the chat and start a session |
| `/call <id> <prompt>` | Run a one-off sub-agent without changing the binding |
| `/stop` | Stop the running turn and unbind |

Permissions: `plan` (read-only), `edit` (edits inside workdir), `auto`, `ci`, `bypass` (only when
`allow_bypass` is on). Headless runs have no interactive prompt: anything needing approval is denied
and the reason is shown in chat.

### 10. Skills

**Launcher → Skills**: choose Claude Code/Codex, Global/Project, and the Installed/Browse tab.
Install uses `npx skills@1.7.0 --copy`; toggling moves a skill to `.disabled/`. Project scope is
fenced by `allowed_roots`. Marketplace installs need Node 22.20+.

### 11. Launcher and client integration

**Agent launcher** configures and opens:

- **Claude Code (Terminal)** / **Codex**
- **VS Code / VSCodium / Cursor** (auto-detected via `PATH`)

key-router writes only its managed entries (`ANTHROPIC_BASE_URL`, `ANTHROPIC_API_KEY`,
`ANTHROPIC_MODEL=kr-claude` + `modelPicker`; `model_provider = "key-router"`,
`model_catalog_json`). **Settings → Client integration → Remove key-router** removes only those
entries and keeps your own config.

## Configuration files

| File | Purpose |
| --- | --- |
| `.env` | `HOST` / `PORT` (default `127.0.0.1` / `8082`) |
| `secrets.json` | API keys, custom keys, base URL overrides, `tool_keys` (gitignored, `0600`) |
| `config.json` | `model_mappings`, `custom_providers`, `runtime`, `image_limits`, `notifications` |
| `agents.json` | Agent bridge config and `allowed_roots` (gitignored; template `agents.example.json`) |

Architecture, module map, request flows and invariants: [ARCHITECTURE.md](ARCHITECTURE.md).
Coding-agent workflow and test requirements: [AGENTS.md](AGENTS.md).

## Development

```bash
python -m pytest test/ -v
cd webui && npm run build && npm run lint
```

Adding a provider in code: see [provider/CUSTOM_PROVIDER_GUIDE.md](provider/CUSTOM_PROVIDER_GUIDE.md).

## License

MIT — see [LICENSE](LICENSE). © 2026 [huynhhoang04](https://github.com/momadhuynh04)
