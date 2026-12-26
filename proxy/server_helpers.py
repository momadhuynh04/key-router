import datetime
import json
import os
import platform
import shutil
import subprocess

from config.codex_models import route_display_name

PROXY_URL = "http://127.0.0.1:8082"
CLAUDE_MANAGED_ROUTE_PREFIX = "key-router route '"
CLAUDE_BUILTIN_ALIASES = {"opus", "sonnet", "haiku", "fable", "claude"}

IDE_DEFINITIONS = [
    {"id": "vscode", "name": "VS Code", "binary": "code", "config_dir": "Code", "supports_claude_extension": True},
    {"id": "vscodium", "name": "VSCodium", "binary": "codium", "config_dir": "VSCodium", "supports_claude_extension": True},
    {"id": "cursor", "name": "Cursor", "binary": "cursor", "config_dir": "Cursor", "supports_claude_extension": True},
]

def _detect_ides():
    detected = {}
    for ide in IDE_DEFINITIONS:
        binary_path = shutil.which(ide["binary"])
        if binary_path:
            version = ""
            try:
                result = subprocess.run([binary_path, "--version"], capture_output=True, text=True, timeout=5)
                version = result.stdout.strip().split("\n")[0] if result.returncode == 0 else ""
            except Exception:
                pass
            detected[ide["id"]] = {
                "binary": binary_path,
                "version": version,
                "name": ide["name"],
                "config_dir": ide["config_dir"],
                "supports_claude_extension": ide["supports_claude_extension"],
                "last_detected": datetime.datetime.now().isoformat()
            }
    return detected

def _save_ide_detection(detected):
    config_path = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "config.json")
    data = {}
    if os.path.exists(config_path):
        with open(config_path, "r", encoding="utf-8") as f:
            try:
                data = json.load(f)
            except json.JSONDecodeError:
                pass
    data["ide_detected"] = detected
    with open(config_path, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2)

def _get_ide_settings_path(config_dir):
    system = platform.system()
    home = os.path.expanduser("~")
    if system == "Linux":
        return os.path.join(home, ".config", config_dir, "User", "settings.json")
    elif system == "Windows":
        return os.path.join(os.environ.get("APPDATA", ""), config_dir, "User", "settings.json")
    else:
        return os.path.join(home, "Library", "Application Support", config_dir, "User", "settings.json")

def _safe_merge_json(filepath, updates):
    data = {}
    if os.path.exists(filepath):
        with open(filepath, "r", encoding="utf-8") as f:
            try:
                data = json.load(f)
            except json.JSONDecodeError:
                pass
    changed = False
    for key, value in updates.items():
        if isinstance(value, dict) and isinstance(data.get(key), dict):
            for sub_key, sub_value in value.items():
                if data[key].get(sub_key) != sub_value:
                    data[key][sub_key] = sub_value
                    changed = True
        else:
            if data.get(key) != value:
                data[key] = value
                changed = True
    if changed:
        os.makedirs(os.path.dirname(filepath), exist_ok=True)
        with open(filepath, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2)
    return changed

def _proxy_env() -> dict:
    return {
        "ANTHROPIC_BASE_URL": PROXY_URL,
        "ANTHROPIC_API_KEY": "key-router",
        "OPENAI_BASE_URL": f"{PROXY_URL}/v1",
        "KEY_ROUTER_API_KEY": "key-router",
        "FREECLAUDE_API_KEY": "key-router",
    }

def _claude_route_for_settings(data):
    """Return (slug, target) for the Claude Code route matching its selected model."""
    try:
        from config.model_map import model_mapper

        mappings = dict(model_mapper.get_all())
        if not mappings:
            return "", ""
        current = str(data.get("model") or "").strip()
        if current:
            try:
                key, target = model_mapper.match(current)
                if key and target and key != "codex":
                    return _claude_slug(key), target
            except Exception:
                pass
        if "claude" in mappings and mappings["claude"]:
            return _claude_slug("claude"), mappings["claude"]
        for key, target in mappings.items():
            if "claude" in str(key).lower() and target:
                return _claude_slug(key), target
    except Exception:
        pass
    return "", ""


def _claude_slug(mapping_key):
    """Prefix built-in aliases so Claude Code treats them as our custom model.

    The prefixed id still resolves through ModelMapper's keyword/family fallback.
    """
    if mapping_key in CLAUDE_BUILTIN_ALIASES:
        return f"kr-{mapping_key}"
    return mapping_key


def _claude_behaves_as(current_model):
    model = str(current_model or "").lower()
    if "opus" in model:
        return "claude-opus-4-8"
    if "sonnet" in model:
        return "claude-sonnet-4-6"
    if "haiku" in model:
        return "claude-haiku-4-5"
    if "fable" in model:
        return "claude-fable-5-1"
    return "claude-sonnet-4-6"


def _apply_claude_model_display(data):
    slug, target = _claude_route_for_settings(data)
    if not slug or not target:
        return False
    changed = False
    env = data.get("env")
    if not isinstance(env, dict):
        env = {}
        data["env"] = env
        changed = True
    if env.get("ANTHROPIC_MODEL") != slug:
        env["ANTHROPIC_MODEL"] = slug
        changed = True
    option = {
        "model": slug,
        "label": route_display_name(target),
        "description": f"{CLAUDE_MANAGED_ROUTE_PREFIX}{slug}' -> {target}",
        "behavesAs": _claude_behaves_as(data.get("model")),
    }
    # Keep the user's own rows; replace only key-router's managed row.
    picker = data.get("modelPicker")
    if isinstance(picker, dict) and isinstance(picker.get("options"), list):
        options = [
            row for row in picker["options"]
            if not (
                isinstance(row, dict)
                and str(row.get("description", "")).startswith(CLAUDE_MANAGED_ROUTE_PREFIX)
            )
        ]
        options.append(option)
        new_picker = dict(picker)
        new_picker["options"] = options
    else:
        new_picker = {"options": [option], "replaceBuiltInOptions": True}
    if data.get("modelPicker") != new_picker:
        data["modelPicker"] = new_picker
        changed = True
    return changed


def _claude_points_at_proxy(data):
    env = data.get("env")
    if not isinstance(env, dict):
        return False
    return str(env.get("ANTHROPIC_BASE_URL", "")).rstrip("/") == PROXY_URL


def _setup_claude_env():
    path = claude_settings_path()
    data = _read_json_file(path)
    changed = False
    env = data.get("env")
    if not isinstance(env, dict):
        env = {}
        data["env"] = env
        changed = True
    for key, value in {
        "ANTHROPIC_BASE_URL": PROXY_URL,
        "ANTHROPIC_API_KEY": "key-router",
    }.items():
        if env.get(key) != value:
            env[key] = value
            changed = True
    if _apply_claude_model_display(data):
        changed = True
    if changed:
        _write_json_file(path, data)
    return changed


def sync_claude_model_display(settings_path=None):
    """Refresh the model label in an already-configured Claude Code settings file."""
    path = settings_path or claude_settings_path()
    data = _read_json_file(path)
    if not _claude_points_at_proxy(data):
        return False
    if not _apply_claude_model_display(data):
        return False
    _write_json_file(path, data)
    return True


def claude_settings_path() -> str:
    return os.path.join(os.path.expanduser("~"), ".claude", "settings.json")


def _read_json_file(path):
    if not os.path.exists(path):
        return {}
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, json.JSONDecodeError):
        return {}
    return data if isinstance(data, dict) else {}


def _write_json_file(path, data):
    parent = os.path.dirname(path)
    if parent:
        os.makedirs(parent, exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2)
        f.write("\n")


def claude_code_configured() -> bool:
    """True when Claude Code's settings still point at this proxy."""
    return _claude_points_at_proxy(_read_json_file(claude_settings_path()))


def _remove_ide_login_override():
    """Drop `claudeCode.disableLoginPrompt` so the extension's own login prompt works again."""
    removed = []
    for ide in IDE_DEFINITIONS:
        path = _get_ide_settings_path(ide["config_dir"])
        data = _read_json_file(path)
        if data.get("claudeCode.disableLoginPrompt") is True:
            data.pop("claudeCode.disableLoginPrompt", None)
            try:
                _write_json_file(path, data)
            except OSError:
                continue
            removed.append(path)
    return removed


def uninstall_claude_code(settings_path=None):
    """Remove the env entries key-router added to Claude Code's settings.

    Only values that still point at this proxy are touched, so a user's own
    ANTHROPIC_BASE_URL/ANTHROPIC_API_KEY survive untouched.
    """
    path = settings_path or claude_settings_path()
    data = _read_json_file(path)
    env = data.get("env")
    removed = []
    if isinstance(env, dict):
        if str(env.get("ANTHROPIC_BASE_URL", "")).rstrip("/") == PROXY_URL:
            env.pop("ANTHROPIC_BASE_URL", None)
            removed.append("ANTHROPIC_BASE_URL")
        if env.get("ANTHROPIC_API_KEY") == "key-router":
            env.pop("ANTHROPIC_API_KEY", None)
            removed.append("ANTHROPIC_API_KEY")
        picker = data.get("modelPicker")
        managed_options = []
        if isinstance(picker, dict) and isinstance(picker.get("options"), list):
            managed_options = [
                row for row in picker["options"]
                if isinstance(row, dict)
                and str(row.get("description", "")).startswith(CLAUDE_MANAGED_ROUTE_PREFIX)
            ]
        managed_models = {row.get("model") for row in managed_options if row.get("model")}
        env_model = env.get("ANTHROPIC_MODEL")
        if env_model in managed_models or env_model in {"kr-claude", "kr-opus", "kr-sonnet", "kr-haiku", "kr-fable"}:
            env.pop("ANTHROPIC_MODEL", None)
            removed.append("ANTHROPIC_MODEL")
        if not env:
            data.pop("env", None)
    if isinstance(data.get("modelPicker"), dict):
        picker = data["modelPicker"]
        options = picker.get("options")
        if isinstance(options, list):
            kept = [
                row for row in options
                if not (
                    isinstance(row, dict)
                    and str(row.get("description", "")).startswith(CLAUDE_MANAGED_ROUTE_PREFIX)
                )
            ]
            if len(kept) != len(options):
                removed.append("modelPicker")
                if kept:
                    new_picker = dict(picker)
                    new_picker["options"] = kept
                    data["modelPicker"] = new_picker
                else:
                    data.pop("modelPicker", None)
    if removed:
        _write_json_file(path, data)
    return {
        "changed": bool(removed),
        "settings_path": path,
        "removed": removed,
        "ide_settings": _remove_ide_login_override(),
    }

def _setup_ide_settings(config_dir):
    settings_path = _get_ide_settings_path(config_dir)
    return _safe_merge_json(settings_path, {
        "claudeCode.disableLoginPrompt": True
    })

def _launch_ide(binary, cwd):
    env = os.environ.copy()
    env.update(_proxy_env())
    subprocess.Popen([binary, "--new-window", cwd], start_new_session=True, env=env)

def _find_linux_terminal():
    terminals = [
        "gnome-terminal", "konsole", "xfce4-terminal", "lxterminal",
        "alacritty", "kitty", "foot", "terminology", "xterm"
    ]
    for term in terminals:
        if shutil.which(term):
            return term
    return None

def _launch_terminal(cmd, cwd):
    system = platform.system()
    env = os.environ.copy()
    env.update(_proxy_env())
    if system == "Windows":
        import base64
        ps_cmd = cmd.replace('&&', ';')
        encoded = base64.b64encode(ps_cmd.encode('utf-16-le')).decode('ascii')
        return subprocess.Popen(
            f'start "" powershell -NoExit -EncodedCommand {encoded}',
            shell=True, cwd=cwd, env=env
        )
    elif system == "Linux":
        terminal = _find_linux_terminal()
        if not terminal:
            raise RuntimeError("No terminal emulator found. Install gnome-terminal, konsole, xterm, etc.")
        if terminal == "gnome-terminal":
            term_cmd = [terminal, "--working-directory", cwd, "--", "bash", "-c", f"{cmd}; exec bash"]
        elif terminal == "konsole":
            term_cmd = [terminal, "--workdir", cwd, "-e", "bash", "-c", f"{cmd}; exec bash"]
        elif terminal == "kitty":
            term_cmd = [terminal, "--directory", cwd, "bash", "-c", f"{cmd}; exec bash"]
        elif terminal == "alacritty":
            term_cmd = [terminal, "--working-directory", cwd, "-e", "bash", "-c", f"{cmd}; exec bash"]
        elif terminal == "foot":
            term_cmd = [terminal, "--working-directory", cwd, "bash", "-c", f"{cmd}; exec bash"]
        else:
            term_cmd = [terminal, "-e", f"bash -c 'cd {cwd} && {cmd}; exec bash'"]
        return subprocess.Popen(term_cmd, env=env, start_new_session=True)
    else:
        escaped_cwd = cwd.replace('"', '\\"')
        escaped_cmd = cmd.replace('"', '\\"')
        apple_script = f'tell app "Terminal" to do script "cd \\"{escaped_cwd}\\"; {escaped_cmd}"'
        return subprocess.Popen(
            ["osascript", "-e", apple_script],
            env=env
        )

def _resolve_launch(request, cli_cmd: str):
    import urllib.parse
    base_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    target_cwd = base_dir
    if request.repo_url:
        projects_dir = os.path.join(base_dir, "projects")
        os.makedirs(projects_dir, exist_ok=True)
        parsed_url = urllib.parse.urlparse(request.repo_url)
        path_parts = parsed_url.path.strip("/").split("/")
        repo_name = path_parts[-1] if path_parts else "repo"
        if repo_name.endswith(".git"):
            repo_name = repo_name[:-4]
        repo_path = os.path.join(projects_dir, repo_name)
        if os.path.exists(repo_path):
            cmd = f'cd "{repo_path}" && {cli_cmd}'
        else:
            cmd = f'cd "{projects_dir}" && git clone {request.repo_url} && cd "{repo_name}" && {cli_cmd}'
    else:
        if request.path and os.path.isdir(request.path):
            target_cwd = request.path
        cmd = cli_cmd
    return cmd, target_cwd


def init_routers_file():
    pass
