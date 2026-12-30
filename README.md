# key-router

Local FastAPI proxy that lets Claude Code and Codex use OpenRouter, DeepSeek, Google AI Studio,
Command Code, or any OpenAI/Anthropic-compatible API — with full tool fidelity, thinking mode and
streaming. A React + Tailwind dashboard manages client model exposure, providers, test runs,
client integrations, agents, tools and skills.

**Docs:** [Architecture](ARCHITECTURE.md) · [CHANGELOG](CHANGELOG.md) · [Agent guide](AGENTS.md) · [License](LICENSE)

## Features

- **Claude Code + Codex**: `POST /v1/messages`, `POST /v1/chat/completions`, `POST /v1/responses`.
- **Multi-provider**: OpenRouter, DeepSeek, Google AI Studio, built-in Command Code and custom
  OpenAI/Anthropic providers. Direct addressing via `<provider>/<model>` bypasses any default.
- **Direct model pickers**: **Client integration** exposes curated (or all) `provider/model` ids to
  Claude Code (`modelPicker`) and Codex (`~/.codex/key-router-models.json`), so the model is chosen
  natively in each client instead of editing routes on the dashboard.
- **Thinking + streaming**: DeepSeek `reasoning_content` and Gemini `thoughtSignature` fixes;
  Anthropic/OpenAI/Responses SSE; agentic retry and context recovery.
- **Image context limit**: prunes old images by `max_images`/`max_bytes`, keeping recent and
  `cache_control`-marked images.
- **MCP-friendly**: client tools and MCP servers pass through unchanged; the proxy does not ship a
  built-in web search backend.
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

### 2. Client integration

Open the **Client integration** tab:

1. Press **Refresh model list** to fetch models from every provider you have configured.
2. Choose one shared **Default model** and tick the models to **Expose** (or **Expose all**).
3. Press **Save shared models** to write both clients' configs; press **Connect** on first use if a
   client is not connected yet.
4. Both Claude Code and Codex see that shared model pool in their native picker and send the
   chosen `provider/model` id directly to key-router (for example
   `commandcode/deepseek/deepseek-v4.1-flash`).

**Connect clients** lists Claude Code, Codex, VS Code, VSCodium and Cursor with three states:
**Connected**, **Not connected**, or **Not installed**. Clients detected on the machine can be
connected; clients that are not installed cannot be connected. IDE Connect toggles only the Claude Code extension's `claudeCode.disableLoginPrompt` User setting
(reload the IDE window to apply); the Codex extension uses the Codex config/env connection above.

Claude Code gets a managed `modelPicker` (without a pinned `ANTHROPIC_MODEL`); Codex gets a
generated `~/.codex/key-router-models.json` catalog plus `model_catalog_json` in
`~/.codex/config.toml`. Changes apply when the client starts a new session, reloads, or restarts.
**Sync** rewrites the configured files; each row has its own **Remove** action and **Remove
key-router** restores all connected clients to their own accounts/config.

Legacy family aliases (`claude`, `codex`) remain available for bridge agents and old configs.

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

### 4. Notifications

**Settings → Notifications**: enable/disable, pick the default sound or upload
`wav/mp3/ogg/flac` (max 2 MiB), and **Play test**. The chime only fires when a real agent turn
finishes with no tool call.

### 5. Runtime

**Settings → Runtime**:

- **Stream mode**: `Buffered + retry` (default, retries a stalled reply) or `Stream through`
  (immediate streaming, no retry).
- **Rate limit**: requests per minute and max wait; over the wait limit returns 429.
- **Codex context window**: writes `model_context_window` into `~/.codex/config.toml` so Codex
  auto-compacts at the right threshold.

### 6. Test lab

**Test lab** runs one headless agent turn (Claude Code or Codex) inside an
`agents.json::allowed_roots` folder, optionally with an image. Scenarios:

- `quick-check`: image understanding, HTML/Markdown artifacts, OS/languages, shell command budget.
- `image-pruning`: reads image limits and reports pruning results.

The model field accepts `provider/model` directly. Artifacts go to
`<workdir>/.key-router-testlab/<run-id>/`.

### 7. Personal tools

**Tools** installs small apps from GitHub or a local folder. Each tool is a repo with `tool.json`
(`id`, `name`, `start`, `health`, `default_port`, `env`), runs on a loopback port and opens in an
iframe inside the dashboard. Credentials are entered in the tool's own Settings, stored in
`secrets.json::tool_keys`, and exposed through a session-token-protected endpoint (`X-Tool-Token`).

Bundled sample: `tools/git-tool/` (branches, PRs/issues, commit/push workflow, discussions, repo discovery).

### 8. Agent bridge (Open WebUI)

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

### 9. Skills

Open the **Skills** tab: pick a project folder (with recent-folder shortcuts) for project-level
skills, or leave it blank for global skills. Choose Claude Code/Codex, Global/Project, and the
Installed/Browse tab. Install uses `npx skills@1.7.0 --copy`; toggling moves a skill to
`.disabled/`. Project scope is fenced by `allowed_roots`. Marketplace installs need Node 22.20+.

### 10. IDE integrations

VS Code, VSCodium and Cursor live in **Client integration → Connect clients** alongside Claude Code
and Codex. Connect writes only `claudeCode.disableLoginPrompt` (Claude Code extension sign-in prompt override)
into that editor's User settings; reload the IDE window to apply. Codex extension has no equivalent
setting and relies on the Codex connection. Remove deletes that managed key and leaves other editor
settings untouched. The legacy Agent launcher (terminal/IDE/Git-repo launching) was removed.

## Configuration files

| File | Purpose |
| --- | --- |
| `.env` | `HOST` / `PORT` (default `127.0.0.1` / `8082`) |
| `secrets.json` | API keys, custom keys, base URL overrides, `tool_keys` (gitignored, `0600`) |
| `config.json` | shared `client_models` (`default_model`, `selected`), legacy `model_mappings`, `custom_providers`, `runtime`, `image_limits`, `notifications` |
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

MIT — see [LICENSE](LICENSE). © 2027 [huynhhoang04](https://github.com/momadhuynh04)
