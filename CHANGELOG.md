# Changelog

All notable changes to **key-router**. The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/).

The version shown in the dashboard is `APP_VERSION` in `webui/src/App.tsx`; bump it together with the
matching section here. Releases before 0.1.32 are tracked in git history (`git log --oneline`).

## [0.1.35] — 2026-12-26

### Added

- **Built-in Command Code provider** (`commandcode`, part of #16) — `CommandCodeProvider`
  inherits `OpenAIBaseProvider`, uses `https://api.commandcode.ai/provider/v1` as its default base
  URL (overridable in Settings) and owns `secrets.json::keys.commandcode` so it no longer has to
  be a hand-made custom provider. Direct addressing keeps slashes in the model id
  (`commandcode/deepseek/deepseek-v4.1-flash`); `/api/available-models` fetches the live `/models`
  list (119 models at time of writing) with a fallback list. On startup, an existing custom
  provider pointing at the same base URL is migrated: its key moves to the built-in slot, routes
  are repointed to `commandcode/...`, and the duplicate custom entry/key is removed.
- **Agent finish sound notifications** — the proxy plays a loud default chime when a Codex
  (`/v1/responses`), Claude Code (`/v1/messages`) or OpenAI chat turn finishes with a final reply
  (no tool call, not truncated, not a compaction request; debounced so retries do not stack).
  Configured in **Settings → Notifications** (`config.json::notifications`: `enabled`, `sound`):
  the default WAV is generated on first use, and custom wav/mp3/ogg/flac files (max 2 MiB) can be
  uploaded, selected, previewed with **Play test** and deleted. Playback uses
  paplay/pw-play/aplay/ffplay/mpv on Linux, afplay on macOS, winsound/ffplay on Windows.
- **Codex model passthrough** — Codex now shows the actual routed model instead of its bundled
  GPT default. key-router generates `~/.codex/key-router-models.json` from
  `config.json::model_mappings` and points `~/.codex/config.toml::model_catalog_json` at it, so a
  route like `codex -> commandcode/deepseek/deepseek-v4.1-flash` appears in the Codex model
  picker/status as `deepseek-v4.1-flash (kr-commandcode)`. Entries clone tool/shell metadata and
  instructions from `~/.codex/models_cache.json` (with a built-in fallback) so code mode,
  `exec_command`/`apply_patch`, context window and instructions keep working; distinct routes
  are listed, a configured Codex `model` slug is preserved, and the catalog is refreshed on Codex
  setup, route save, context-window save and proxy startup. Uninstall removes only key-router's
  `model_catalog_json` and catalog file. (Codex ignores `response.model`, and a mismatched
  `openai-model` header makes it emit a false "high-risk cyber activity" warning — the catalog is
  the real contract.)
- **Claude Code model label** — Claude Code now shows the routed model too (e.g.
  `deepseek-v4.1-flash (kr-commandcode)` instead of `Fable 5.1`). key-router writes a managed
  `modelPicker` row plus `ANTHROPIC_MODEL=kr-claude` into `~/.claude/settings.json`; prefixed
  aliases still resolve through the matched key-router route. `behavesAs` maps the user's selected
  family (`claude-fable-5-1`, `claude-sonnet-4-6`, `claude-opus-4-8`, `claude-haiku-4-5`) so
  Claude Code keeps its prompt profile and context defaults without an "unrecognized model"
  warning. Existing `model`, permissions, `modelSettings` and user picker rows are preserved; the
  label refreshes on setup, route save and proxy startup; uninstall removes only the managed row
  and env entry (keeping a user's own `ANTHROPIC_MODEL` value).
- **Codex context window setting** — Codex decides auto-compaction from its own
  `model_context_window`, not from the proxy, while the routed backend (`codex` → any custom
  provider model) can have a very different window. **Settings → Runtime → Codex context window**
  (stored as `runtime.codex_context_window`, 0 = unset) is written to `~/.codex/config.toml` as
  `model_context_window` on Codex setup and when the setting is saved; uninstall removes it only
  when it still matches the value key-router wrote.
- **Streaming usage accounting** — OpenAI-compatible and Gemini streams now send
  `stream_options.include_usage` (with a retry without the field for gateways that reject it) and
  report `input_tokens`, `cache_read_input_tokens` and `reasoning_tokens` in `message_delta`; when
  an upstream omits usage, a dependency-free token estimate is reported instead of 0. Responses
  `response.completed.usage` now carries real input/cached/reasoning counts so Codex (and Claude
  Code via `message_start`) actually knows how full the context is.
- **Router-level context recovery for every provider** — `proxy/context_shrink.py` shrinks the
  internal `AnthropicRequest` safely (old images → huge `tool_result` text → oldest turn groups,
  preserving `tool_use`/`tool_result` pairing) and `proxy/context_recovery.py` retries
  non-streaming and pre-first-event streaming calls with it. Works for OpenAI-compatible,
  Anthropic-native and Gemini adapters in both `stream` and `retry` modes.
- **Codex Responses contract coverage** — freeform `custom` tools (e.g. `apply_patch`) get a
  string-input wrapper schema and round-trip as `custom_tool_call`/`custom_tool_call_output`;
  namespaces are preserved (duplicate bare names get a deterministic alias mapped back on output);
  `temperature`, `top_p`, `parallel_tool_calls`, `reasoning.effort` and `text.format` pass through;
  `tool_choice: "none"` actually withholds tools; all reasoning summary entries (and
  `content[].reasoning_text`) are replayed; truncated streams end with `response.incomplete`; and
  Anthropic-native requests default `max_tokens` and strip proxy-only fields.
- **Image byte budget** — image pruning was count-only (`max_images`), so a session with ~70
  screenshots (~33 MB) stayed under the 100-image cap but still exceeded the upstream's 32 MB
  body limit. `config.json::image_limits::max_bytes` (default **28 MB**) now caps the total image
  payload; the oldest images are dropped until the request fits, keeping `keep_recent` and
  `cache_control` images. Per-route overrides work the same way, and the value is editable in
  **Settings → Image context**.
- **OpenRouter mandatory-reasoning diagnostics** — the adapters query `/v1/model/<id>` once per
  model (cached for an hour, failures treated as non-mandatory) to learn whether reasoning can be
  disabled. See the fixes below for how that is applied.

### Fixed

- **Notification sound after every model call** — the finish chime now fires only for a real
  agent request (`turn_detection.should_notify`: at least one non-web tool, not a compaction, not
  a Claude Code side query) whose response ends without a tool call. Claude Code's auto-mode
  classifier and WebSearch side queries, title helpers and Codex compaction requests no longer
  trigger it. Responses tool-item detection also covers every `*_call` item.
- **Web search redesigned without SearXNG** — the built-in backend uses Bing RSS with a Bing HTML
  fallback (no API key, no container, no URL to configure). The function tool is now `web_search`
  (`web_search_xng`/`websearch`/`WebSearch` remain aliases) and works in both stream modes:
  `websearch.stream_with_search` suppresses only the search tool blocks and re-calls the provider
  inside the same client stream, so normal turns still stream token-by-token. Claude Code's built-in
  `WebSearch` side query (`web_search_20250305`) is answered directly with synthetic
  `server_tool_use` + `web_search_tool_result` blocks (with domain filtering), so it no longer
  returns empty `No links found` results. Settings → Web search now just shows status/probe and
  the old SearXNG URL setting/endpoints were removed.
- **Documentation split** — `README.md` is now a concise English installation/feature guide with
  all screenshots removed; the architecture declaration, module map, request flows and storage
  files live in `ARCHITECTURE.md` (linked from README and AGENTS). CHANGELOG and test counts
  updated for 0.1.35.
- **Codex `context_length_exceeded` loop / screenshot error** — three root causes fixed:
  streaming `usage.input_tokens` was always `0` so Codex never auto-compacted; every error was
  rewritten to `code: "api_error"`/`null`, hiding `context_length_exceeded` from Codex's
  `ContextWindowExceeded` branch (it retried the same oversized request blindly); and context
  recovery was a single-shot OpenAI-compat-only image/history drop that could break tool-pairing.
  The proxy now preserves error classification (`response.failed` / HTTP 400 with
  `code: "context_length_exceeded"`, `type: "invalid_request_error"`, `param: "input"` for
  Responses), recognises OpenAI/Anthropic/Gemini context wording, delays `message_start` until
  upstream status/first chunk is known (so stream recovery can run before any event), and maps
  in-stream error events to the same Codex error shape.
- **Codex `exec` tool calls returning `aborted`** — Codex code mode declares a freeform
  `custom exec` tool. Mapping the call back to a `function_call` named `exec` made Codex reject
  it with `tool exec invoked with incompatible payload`; with no tool output recorded, history
  normalization filled in Codex's synthetic `aborted` placeholder and the model retried forever.
  The proxy now replies with a `function_call` named the bare `exec_command` (no namespace) for
  this special case, while other `custom` tools (e.g. `apply_patch`) use `custom_tool_call`.
  Truncated function-call arguments are also normalized to valid JSON (`{}`) so a cut-off call
  cannot poison later turns.
- **Codex errors losing their code/type** — Responses/OpenAI chat errors now preserve the
  upstream `code`/`type`/`param` when the body carries them instead of wrapping everything in a
  generic `api_error` string; `response.failed` events include a full response object and
  `sequence_number`.
- **Thinking tags not stripped** — `_clean_thinking_text` / `_clean_thinking_delta` used
  malformed `<think>` patterns (`" thinking.*?"` / `" response"`), leaking tags into reasoning
  summaries; fixed and applied to streamed text deltas. Streaming also ignores unsupported
  content-block types without consuming an `output_index`, and drops orphan deltas that arrive
  before a `content_block_start`.
- **`400 Reasoning is mandatory…` on OpenRouter models that cannot disable reasoning** —
  models such as `meta/muse-ember-1.1:free`, `minimax/minimax-m2.5` and Claude on OpenRouter
  report `reasoning.mandatory = true`. Claude Code sends `thinking: {type: "disabled"}` on its
  small non-agentic calls (`tools=0, max_tokens=64`), which OpenRouter rejects with
  `400 Reasoning is mandatory for this endpoint and cannot be disabled.` On Chat Completions the
  same faulty assumption shows up differently: the model spends the tiny budget thinking and
  returns empty content with `finish_reason: "length"`. The OpenRouter adapters now re-enable
  reasoning (`thinking` on Messages, `reasoning` on Chat) and raise `max_tokens` above the
  reasoning budget so a visible answer still fits.
- **Codex tool-call loop on mandatory-reasoning models** — with `codex` routed to a model such as
  `openrouter/meta/muse-ember-1.1:free`, Codex omits `max_output_tokens`. The model then reasoned
  at its default effort, consumed the whole output budget, and returned `exec_command` with empty
  `arguments`, so Codex failed to parse the call and retried indefinitely (the UI showed repeated
  narration messages). A missing `max_tokens` is now handled like a tiny one for mandatory models:
  reasoning is capped (`reasoning.max_tokens`) and the request gets a normal agentic floor
  (`max_tokens: 8192`).
- **Codex code-mode `exec` tool** — the VS Code extension sends a freeform `custom` tool named
  `exec` (raw JavaScript) inside an `additional_tools` input item, with no JSON parameter schema.
  The proxy renamed it to `exec_command` but attached an empty schema, so models answered
  `exec_command` with `arguments: {}` and Codex looped on `missing field 'cmd'`. The mapping now
  carries the real `exec_command` schema (`cmd` required) and also exposes the direct
  `view_image` / `write_stdin` tools that code mode hides inside `tools.*`. Without
  `view_image`, a model asked to inspect an image fell back to `echo`-style no-op commands and
  looped instead of looking at the file.
- **Codex `context_length_exceeded` after viewing images** — `function_call_output` items whose
  `output` is a list of `input_image` parts (Codex's `view_image` result) were JSON-stringified
  into a `tool_result` text block, so the raw base64 counted as text tokens and a few screenshots
  blew the model's 1M context. Image parts now become real image blocks. As a safety net, an
  OpenAI-compatible provider that answers `context_length_exceeded` retries once after replacing
  all but the newest image (or truncating the history when there is no image).
- **400 `provider rejected this request` on parallel tool calls** — Claude Code emits one
  assistant turn per parallel tool call (e.g. two `Read`s), and the OpenAI-compatible history
  then carried two adjacent assistant `tool_calls` messages, which upstreams reject.
  `_repair_tool_call_pairing` now merges consecutive assistant tool turns and defers user
  messages (the image follow-ups from `tool_result` blocks) until after the whole tool block,
  so the real results are no longer replaced by "no result" placeholders.
- **400 on Codex with large tool sets** — Codex sends namespaced tools; Gmail and Calendar both
  expose `_get_profile`, and OpenAI-compatible upstreams reject duplicate function names.
  `_unwrap_additional_tools` now keeps the first occurrence of each name.
- **Request body over the upstream 32 MB limit** — see the image byte budget above; a long
  session now prunes down to the configured payload instead of failing with
  `invalid_request_error, param: messages`.
- **`start.sh` / `dev.sh` work when double-clicked** — a file manager runs the script with an
  arbitrary working directory, so the relative `venv/bin/activate` check failed. Both scripts now
  `cd` to their own directory (resolving symlinks) before doing anything, so they run from anywhere.
- **Scripts survive a moved or renamed checkout** — `venv/bin/activate` hardcodes the absolute path
  the environment was created at; after a rename, `source venv/bin/activate` silently left `python`
  pointing at the system interpreter and `uvicorn` was missing. Both scripts now build `PATH` from
  the current location and stop with an explicit "recreate the venv" message when `uvicorn` cannot
  be imported.
- **Double-click shows the log** — with no TTY the banner, errors and `Ctrl+C` handling were
  invisible. Both scripts re-exec inside a terminal emulator (Konsole, GNOME Terminal,
  xfce4-terminal, `x-terminal-emulator`, Alacritty, Kitty, xterm) and pause on failure so the error
  stays readable.

### Configuration

`config.json::notifications` controls the finish chime (`true` by default):

```json
{
  "notifications": {
    "enabled": true,
    "sound": "default"
  }
}
```

Custom sounds are stored in `.key-router/notifications/` (gitignored).

`config.json::runtime` adds `codex_context_window` (0 = leave Codex's own value alone):

```json
{
  "runtime": {
    "stream_mode": "retry",
    "rate_limit_rpm": 0,
    "rate_limit_max_wait_sec": 120,
    "codex_context_window": 0
  }
}
```

`config.json::image_limits` now accepts `max_bytes` (bytes of image payload per request,
default `28000000`, per-route override supported):

```json
{
  "image_limits": {
    "enable": true,
    "max_images": 100,
    "keep_recent": 1,
    "placeholder": true,
    "max_bytes": 28000000,
    "routes": {}
  }
}
```

### Tested with

- Arch Linux, Python **3.14.6**
- Claude Code **2.1.319** (CLI) and **2.1.358** (VS Code extension)
- Codex **0.180.0-alpha.5.1** (VS Code extension) and **0.149.0** (CLI)
- `python -m pytest` — **601 passed**
- `webui`: `npm run build` + `npm run lint` (0 warnings, 0 errors)

## [0.1.34] — 2026-12-08

### Added

- **Image context limit** — long agent sessions accumulated every earlier screenshot until the
  upstream rejected the request with HTTP 400 ("this request carries N images"). The proxy now
  counts image blocks in the outgoing `AnthropicRequest` (top-level and nested in `tool_result`
  content) after ingress conversion and before `translate_request`, so it works for every provider
  and every ingress (`/v1/messages`, `/v1/chat/completions`, `/v1/responses`). Once the request
  would exceed the cap, the oldest images are replaced with a text placeholder (or removed);
  `keep_recent` guards the newest ones, client-marked `cache_control` images are pruned last, and
  message/tool-call structure is preserved. Configured in **Settings → Image context** with
  per-route overrides (`config.json::image_limits`, read per request). Pruning is logged.
- **Test lab `image-pruning` scenario** — the agent reads `/api/settings` and reports the limits;
  the run records `image_prune` (enabled, cap, images pruned during the run) and is judged against
  it.
- **Web search status check** — `GET /api/settings/web-search/status` probes the configured SearXNG
  instance (latency, usable results, dropped results, error), and Settings → Web search shows
  **Online** / **Offline** with a **Test** button instead of only "configured".

- **Personal tools (Tools tab)** — an optional hub for your own small apps. Tools are separate
  GitHub repos with a `tool.json` manifest (`start`, optional `setup`, `health`, `default_port`,
  `env`); install by `owner/repo` (or a local folder) into the repo's `tools/<id>/` root
  (safe tarball extract, 100 MB cap), start it on a free loopback port, and embed its UI in an
  iframe. Stop kills the whole process group and reaps the child; Uninstall removes the folder.
  Registry (`.key-router/tools.json`) is tracked; runtime/logs/state are gitignored. The old
  `~/.key-router/` tree is migrated on first use.
- **Tool credentials** — `secrets.json` gains a `tool_keys` section. A manifest declares them
  (`"GITHUB_TOKEN": "tool:github"`) and each tool configures them **in its own Settings UI**; reads and
  writes go through `/api/tools/<id>/credentials/<name>` and require that tool's per-start
  `X-Tool-Token`. The dashboard only ever sees masked previews.
- **Git workspace tool** (`tools/git-tool/`, standalone FastAPI + Vite) — GitHub token status,
  branch page (local above remote; every remote branch compared against the selected local branch or
  the default branch with ahead/behind, commit and file diffs both ways; a lane-drawn commit/merge
  graph; switching local branches), and pull requests/issues (list, detail, create, comment,
  open/close). Can be registered from a local folder while developing or installed from GitHub.
- **Git tool workflows** — a **Workflow** tab runs the collaborator loop with a step-by-step log:
  `checkout base → pull --ff-only → checkout -b <task>`; merge the base into a task branch
  (`checkout base → pull → checkout task → merge base`); stage-all + commit; push with upstream.
  Network commands authenticate with the tool's GitHub token through `GIT_CONFIG_*` env vars, so
  the token never appears in argv or in the repo config. Pull requests can be merged from the PR
  detail (merge commit / squash / rebase).
- **PR pages split by role** — pull request creation now lives at the end of the Workflow tab
  (no generic form). Everyone gets **My pull requests** (own PRs with state + GitHub link);
  owners also get the full **Pull requests** page with merge controls. Lists fetch `state=all`
  and filter locally so a merged PR stays visible under the "open" chip.
- **Issues & discussions** — the issues page is rebuilt around a segmented control: issues (state
  chips, labels, detail, comments, create, open/close) and repository discussions read through the
  GitHub GraphQL API (title, category, author, comment count, link). A missing `discussion` scope
  degrades to an inline message instead of a broken page.
- **One Sync button** — the repo header's refresh/fetch pair is merged into a single Sync that
  runs `git fetch --prune` and bumps a version every panel watches, so branches, PRs, issues and
  counts reload in place instead of after switching tabs. Tab counts are also fetched eagerly on
  repo selection.
- **Repo discovery** in the Git tool is token-first — every repo the token can see is listed with
  its role (`owner` / `collaborator` / `organization_member`) and `allowed_roots` are scanned
  (depth 3, pruned, capped) only to mark which of them have a local clone. Clones the token cannot
  reach are hidden; with no token the list falls back to the local scan. Remote-only repos show
  “not found on this machine (or outside allowed roots)”. Sidebar search, All/Local/Remote/Pinned
  filters and pinning; scan roots, depth and refresh live in the tool's Settings tab.
- **Persistent tool state** — `tool.json` can declare `"TOOL_DATA": "tool:data"`; the hub creates
  `.key-router/data/<id>/` and passes it. The Git tool stores its cache, pins and recent repos
  there (`state.json`).
- **Tool reinstall** — the registry records each tool's source repo (local installs read it from the
  git remote). If the install folder is deleted, the card shows **Reinstall** and downloads the
  package again from that repo; without a recorded repo it asks for `owner/repo` once.

### Changed

- **Web search tool renamed to `web_search_xng`** — the proxy's function tool now names its backend,
  so it cannot be confused with a client's hosted `web_search` or with Claude Code's own
  `WebSearch`. `web_search` and `websearch` stay intercepted as aliases, so older prompts and
  clients keep working.
- **Shared process helpers** — `kill_tree` / `pid_alive` / `reap` moved to `proxy/process_utils.py`;
  `pid_alive` now treats zombies as dead so stopped bridge and tool processes do not linger.
- **Tool restart keeps the session token** — `restart` no longer invalidates an embedded iframe, and
  the dashboard picks up a changed `frame_url` without a manual reload.
- **Tool↔UI API version handshake** — `/health` and `/api/settings` report `api_version`; the Git tool
  UI shows an explicit “backend is outdated, restart it” banner instead of silently breaking when a
  new frontend runs against an old process.
- **Tool state moved into the repository** — the hub's registry, tool logs and per-tool data now
  live in `<repo>/.key-router/` (`tools.json`, `logs/<id>.log`, `data/<id>/`) instead of
  `~/.key-router/`. A one-time migration moves the legacy tree on first access; installed tool code
  stays in `<repo>/tools/<id>/`. `.key-router/tools.json` is **tracked** so a fresh clone knows each
  tool's source repo and can Install it; `.key-router/runtime.json` (pid/session token/port), logs
  and data are gitignored.
- **Tools page install states** — a tool whose folder is missing renders greyed out as
  **not installed** with an **Install** action (a corrupt install keeps **Reinstall**). The
  in-dashboard add-tool form was removed; tools are registered personally.
- **Built-in web search** — key-router exposes its own `web_search` function tool on both
  ingresses (`/v1/responses` and `/v1/messages`), renamed `web_search_xng` in this release.
  Queries go to a **self-hosted SearXNG** instance
  configured in Settings → Web search (`secrets.json::web_search.searxng_url`); there is no
  third-party search API and no key, and no scraper fallback — without a URL the tool stays off and
  says so. The tool loop runs in-process, so the model searches and the client only sees the final
  answer. Capped at three searches per turn. Calls a client makes to its own `WebSearch` tool are
  intercepted too, so Claude Code's permission gate never sees them.
- **Test lab web search scenario** — the Test lab runs one headless turn per scenario; the new
  `web-search` scenario asks the agent to search twice and write a sourced report, then checks the
  cited URLs (skipped when SearXNG is not configured). Pick it with the scenario chips next to the
  Claude Code/Codex lane selector.

### Fixed

- **Relative result URLs are dropped** — a SearXNG instance with an engine missing its `base_url`
  returns `http:///go/v1/<token>` redirect wrappers. They are no longer forwarded to the model as
  citable sources; the number dropped is logged and surfaced in the dashboard.
- **Stream mode warning** — Settings now says why `web_search_xng` is not offered while
  `stream_mode = "stream"` (the in-process search loop needs the buffered stream).

## [0.1.33] — 2026-11-04

### Added

- **Test lab (headless Claude Code / Codex)** — a new tab runs one agent turn in a chosen folder
  (inside `allowed_roots`) with optional image input and notes the result per check: image
  understanding, HTML file, OS/machine info, installed languages, Markdown review, and a ≤10 shell
  command budget. The model can be overridden with `provider/model` (e.g.
  `deepseekplatform/deepseek-flash`) which **bypasses Model routing** and calls that provider directly.
  Runs stream steps, show artifacts, can be stopped, and are kept in a 20-run history. Each run writes
  artifacts to `<workdir>/.key-router-testlab/<run-id>/`.
- **Settings page** — a dedicated **Settings** tab manages provider API keys for OpenRouter, DeepSeek,
  Google AI Studio and every custom provider, plus the built-in base URLs. Keys are written to
  `secrets.json` (gitignored, `0600`) and read on every provider instantiation, so saving applies on
  the next request **without restarting the proxy**. The dashboard only ever receives masked previews,
  and `secrets.json` is the only source for keys.
- **Providers page** — custom providers now have a dedicated **Providers** tab under **Model routing**
  with full CRUD: list cards, inline expand for base URL, API type, key status, models, headers and
  the routes that reference the provider, add/edit through the existing modal, and **Fetch models**
  from the provider's `/models` endpoint. Editing keeps the provider ID locked because routes
  reference it.
- **Browse for allowed roots** — the Safety fence in **Agents → Bridge settings** now has a
  **Browse folder** button that appends the picked folder, and a **Browse…** button on each row
  to replace it. It uses the same native folder picker as the launcher.
- **Provider API hint** — the Add custom provider modal now explains that `Anthropic` uses
  `/v1/messages` (only models that endpoint supports, e.g. use OpenAI Compatible for
  DeepSeek/OSS models), while `OpenAI Compatible` uses `/chat/completions`.

### Changed

- **Direct `provider/model` addressing** — every ingress now resolves a requested model written as
  `<builtin|custom-provider>/<model>` directly (e.g. `openrouter/anthropic/claude-sonnet-4.5`),
  bypassing `config.json` routes. The Test lab uses this for its model override.
- **API keys moved from `.env` to `secrets.json`** — `secrets.json` is now the only key source;
  `.env` only holds `HOST`/`PORT`. Custom providers store one key per provider ID instead of
  referencing an ENV name, the form takes the raw key, and an empty key field on edit keeps the
  existing key. Obsolete `api_key_env` values in `config.json` are ignored.
- **Custom-provider CLI takes the raw key** — `add-provider --api-key "sk-..."` now stores the key in
  `secrets.json`; `--api-key-env` was removed. Existing `api_key_env` fields in `config.json` are ignored.
- **Provider deletion is guarded** — `DELETE /api/custom-providers/{id}` now returns `409` with the
  offending routes while any `model_mappings` target still starts with `<id>/`. The dashboard
  disables **Delete** and names the routes to remove or repoint first. The old
  `+ Add custom provider` button on Model routing is now a **Manage providers →** link to the new tab.
- **Add custom provider validation** — when **Submit** is disabled, the modal now lists
  every blocking field (invalid ID, Base URL without `http(s)://`, missing model, …) instead
  of leaving the button greyed out silently. The Base URL hint shows which endpoint is
  called (`<base>/v1/messages` or `<base>/chat/completions`).
- **Agent guide rewritten** — `AGENTS.md` now documents the architecture, module map,
  invariants, testing rules, recipes and release checklist; `CLAUDE.md` imports it.

### Fixed

- **Codex parallel tool calls no longer 400 on Anthropic-native providers** — a Responses history can
  contain several consecutive `function_call` items. Translation used to emit one assistant message per
  call, so strict gateways (DeepSeek `/anthropic`) rejected the first `tool_use` with
  `tool_use ids were found without tool_result blocks immediately after`. Adjacent same-role messages
  are now merged, thinking blocks lead the assistant message, and every `tool_use` is guaranteed a
  matching `tool_result` in the next user message (a placeholder is inserted when an output is missing).
- **Test lab reports the real provider error** — when Claude Code or Codex exits non-zero, the run now
  surfaces the provider/stream error (for example an upstream 400) instead of the CLI's last stderr line.
- **Fetch models uses the stored key** — `GET /api/custom-providers/{id}/models` now resolves the same
  key source as live requests and sends `x-api-key` for Anthropic-native providers.
- **Claude Code `role: "system"` messages no longer break Anthropic-native providers** —
  Claude Code ≥ 2.1.3xx sends its Environment/context block as `messages[1].role = "system"`.
  Anthropic upstreams that only accept `user | assistant` rejected the whole request with
  `Invalid discriminator value. Expected 'user' | 'assistant' at messages.N.role`. The proxy
  now folds every system-role message into the top-level `system` prompt before translation,
  so native Anthropic providers, DeepSeek `/anthropic`, and the OpenAI-compatible path all
  keep the context.
- **`Invalid input at thinking` on follow-up requests** — Claude Code ≥ 2.1.3xx sends
  `thinking: {"type": "adaptive", "display": "updates"}`. The `display` beta hint makes
  strict Anthropic gateways reject the request with `Invalid input at thinking`, so the
  proxy now drops it (`proxy/routers/anthropic.py::_strip_thinking_display`). The thinking
  mode itself is preserved; only the rendering hint is removed.
- **Codex + Anthropic-native providers keep reasoning across tool turns** — Responses
  translation now emits a typed `reasoning` item for Anthropic thinking blocks instead of
  folding them into assistant text. Codex echoes the item back on the next turn, and the proxy
  re-attaches it as a `thinking` block before `tool_use`, so DeepSeek `/anthropic` no longer
  returns `The content[].thinking in the thinking mode must be passed back to the API`.
  Orphan reasoning is merged into the previous assistant message before the next user turn,
  and thinking-only assistant messages are dropped on the OpenAI-compatible path so no empty
  turns are sent upstream.
- **Project scope explains the `allowed_roots` fence** — `GET /api/skills` now returns
  `project.reason` (`outside_roots`, `no_roots`, `not_a_directory`, …) and
  `project.allowed_roots`. The Skills panel states why project scope is disabled, lists the
  configured roots, and points to **Agents → Bridge settings → Safety fence → Allowed roots**
  with a shortcut button. Backend error messages include the allowed roots and the fix.

## [0.1.32] — 2026-11-02

### Added

- **Skills manager (Launcher → Skills)** — Installed/Browse tabs, Claude Code/Codex split,
  Global/Project scope, real enable/disable via `<root>/.disabled/`, SKILL.md preview, and install
  from the skills.sh marketplace or a repo through `npx skills@1.7.0 --copy`. Project writes are
  fenced by `allowed_roots`; system, plugin and symlinked skills are read-only.
- **Unified Claude model route** — a single `claude` key now covers every Claude Code model
  (`claude-*`, opus/sonnet/haiku/fable). Existing `opus`/`sonnet`/`haiku` keys are consolidated on
  load; exact per-model keys still override the family route.
- **Proxy vision passthrough** — pasted images from Codex (`input_image`/`image_url`) and Claude Code
  (`image` blocks) survive request translation: OpenAI-compatible providers receive data-URL
  `image_url` parts, Gemini receives `inlineData`, and remote image URLs are preserved.
- **One-off sub-agents (`/call <id> <prompt>`, aliases `/sub` and `/run`)** — runs any configured agent
  in its own workdir without rebinding the chat. The sub-agent receives a transcript of the chat
  (last 80 messages, 24k chars), and the main agent receives a `[Sub-agent handoff]` block on its next
  turn containing the task, **all tool steps**, and the final result.
- **`ask_user` MCP tool** (`bridge/mcp_ask.py`) — agents can present a question plus numbered options.
  The turn stops there; the next user message is treated as the answer. Registered automatically through
  `--mcp-config` and pre-approved with `--allowedTools`, so no per-agent setup is needed.
- **Image attachments in the bridge** — OpenAI `image_url` / Responses `input_image` parts (base64 data
  URLs or remote URLs) are forwarded to Claude Code as image blocks. Image turns use
  `--input-format stream-json`; text-only turns keep the plain stdin path.
- **Model routing branding** — custom SVG key-router mark (key head + three routed branches), a
  full-bleed hero banner with the GitHub link and `v0.1.32`.
- **Dashboard setup guide** — Connect Open WebUI is now a 3-step guide with copyable Base URL, token, and
  `ENABLE_FORWARD_USER_INFO_HEADERS=True` snippets for Linux/macOS (`start.sh`), Windows (`start.bat`),
  PowerShell, and Docker Compose.
- **Unified command reference** — `/start`, `/call`, `/stop`, `/agents` with aliases and per-command copy
  buttons, plus a copy-all button and a compact Open WebUI preset block.
- **Redesigned Add/Edit agent modal** — Identity, Model & runtime, Permissions, and Advanced sections;
  sticky footer; wider layout; tool allow/deny rules are now a chip editor (pick a tool, add, remove)
  instead of free-form textareas.
- **Tested-with matrix** in the README (Arch Linux, Claude Code 2.1.304, Codex 0.149.0, Open WebUI 0.10.2).

### Fixed

- **Large image events no longer break a turn** — `asyncio.StreamReader.readline()` defaults to 64 KiB per
  line, but Claude Code emits a base64 image in one JSONL event. That surfaced as
  `ValueError: Separator is not found, and chunk exceed the limit` and was mislabelled "Invalid agent
  configuration". The bridge now uses a 64 MiB line limit and reports a clear `RunError` if a line exceeds it.
- **Config errors are labelled correctly** — added `AgentConfigError`; unrelated `ValueError`s no longer
  show up as "Invalid agent configuration".
- **`/call` works before `/start`** — pending questions and sub-agent handoffs now live in a chat-scoped
  meta section (`__meta__` in `state.json`), independent of the bound agent. Existing state files are migrated.
- **`restricted` + `bypass` is rejected** — the UI blocks it and the backend raises
  `restricted mode refuses permission 'bypass' — pick one`.
- **Bridge Base URL** falls back to the configured port when the bridge is stopped instead of showing `—`.
- **Stale docs** — test badge and project-structure count updated to 298 tests.
- **Windows CI** — `parse_source_and_skill` no longer assumes a POSIX `/tmp` path; the absolute-path
  guard is now cross-platform.

### Changed

- Sub-agent handoff now includes **every tool step** (tool + input preview), not just the first 15, and its
  header states that the runs are finished one-off processes, not live peers to message.
- Sub-agent prompts ask for a short final summary, since that is what the main agent receives.
- Agent permission hints clarify that headless runs auto-deny anything that would prompt; the
  "Restricted sandbox" toggle is now "Restricted mode — no command execution" with an explanation of
  `--restricted`.
- README reorganised with a Tested-with section and a changelog link.
- **Model routing UI** — the source dropdown now shows the `CLAUDE`/`CODEX` family routes plus only
  override keys that actually exist in `config.json`; stale OPUS/SONNET/HAIKU options are gone.
- **Launcher** — the Skills manager lives below the launch card; no new top-level tab.

### Tested with

- **Arch Linux**
- Claude Code **2.1.304**
- Codex **0.149.0**
- Open WebUI **0.10.2**
- `skills` CLI **1.7.0** (Node **26.5.1**) — marketplace install/toggle/remove
- `python -m pytest` — **298 passed**
