"""Agent turn-completion sound notifications.

The proxy plays a short, loud chime when a Codex or Claude Code turn finishes
with a final reply (no tool call). Configuration lives in
`config.json::notifications`:

    enabled: true|false (default true)
    sound: "default" or an uploaded filename in .key-router/notifications/

The default chime is generated as a WAV file on first use; users can upload their
own wav/mp3/ogg/flac file from Settings.
"""

import base64
import json
import math
import os
import re
import shutil
import struct
import subprocess
import sys
import tempfile
import threading
import time
import wave
from pathlib import Path
from typing import Any, Dict, List, Optional

BASE_DIR = Path(__file__).resolve().parent.parent
DEFAULT_SOUND = "default"
ALLOWED_EXTENSIONS = (".wav", ".mp3", ".ogg", ".flac")
MAX_SOUND_BYTES = 2 * 1024 * 1024
PLAY_DEBOUNCE_SEC = 0.75

_last_played = 0.0
_play_lock = threading.Lock()
_FILENAME_SAFE_RE = re.compile(r"[^A-Za-z0-9._-]+")
_SOUND_RESERVED = {"default", "default.wav"}


def _get_config_path() -> str:
    return str(BASE_DIR / "config.json")


def _get_sound_dir() -> Path:
    return BASE_DIR / ".key-router" / "notifications"


def _read_config() -> dict:
    path = _get_config_path()
    if not os.path.exists(path):
        return {}
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, json.JSONDecodeError):
        return {}
    return data if isinstance(data, dict) else {}


def _write_config(data: dict) -> None:
    path = _get_config_path()
    directory = os.path.dirname(path) or "."
    os.makedirs(directory, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".config-", suffix=".json", dir=directory)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2)
            f.write("\n")
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            try:
                os.remove(tmp)
            except OSError:
                pass


def _coerce(raw: Any) -> Dict[str, Any]:
    settings: Dict[str, Any] = {"enabled": True, "sound": DEFAULT_SOUND}
    if not isinstance(raw, dict):
        return settings
    if isinstance(raw.get("enabled"), bool):
        settings["enabled"] = raw["enabled"]
    sound = raw.get("sound")
    if isinstance(sound, str) and sound.strip():
        settings["sound"] = sound.strip()
    return settings


def _sanitize_filename(filename: str) -> str:
    name = os.path.basename((filename or "").strip())
    if not name:
        raise ValueError("Sound file name is required")
    path = Path(name)
    stem = _FILENAME_SAFE_RE.sub("_", path.stem).strip("._").lower()
    ext = path.suffix.lower()
    if not stem:
        raise ValueError("Sound file name is required")
    if ext not in ALLOWED_EXTENSIONS:
        allowed = ", ".join(e.lstrip(".") for e in ALLOWED_EXTENSIONS)
        raise ValueError(f"Unsupported sound file type (allowed: {allowed})")
    sanitized = f"{stem}{ext}"
    if sanitized in _SOUND_RESERVED:
        raise ValueError("Sound file name is reserved")
    return sanitized


def list_sounds() -> List[Dict[str, Any]]:
    sounds: List[Dict[str, Any]] = [
        {"id": DEFAULT_SOUND, "name": "Default chime", "builtin": True}
    ]
    sound_dir = _get_sound_dir()
    if sound_dir.is_dir():
        for path in sorted(sound_dir.iterdir()):
            if not path.is_file() or path.suffix.lower() not in ALLOWED_EXTENSIONS:
                continue
            if path.name.lower() in _SOUND_RESERVED:
                continue
            sounds.append({
                "id": path.name,
                "name": path.stem.replace("_", " "),
                "builtin": False,
            })
    return sounds


def get_settings() -> Dict[str, Any]:
    settings = _coerce(_read_config().get("notifications"))
    sounds = list_sounds()
    ids = {item["id"] for item in sounds}
    if settings["sound"] not in ids:
        settings["sound"] = DEFAULT_SOUND
    settings["sounds"] = sounds
    return settings


def set_settings(enabled: bool, sound: str = DEFAULT_SOUND) -> Dict[str, Any]:
    sound = (sound or DEFAULT_SOUND).strip()
    ids = {item["id"] for item in list_sounds()}
    if sound not in ids:
        raise ValueError(f"Unknown sound '{sound}'")
    data = _read_config()
    data["notifications"] = {"enabled": bool(enabled), "sound": sound}
    _write_config(data)
    return get_settings()


def save_uploaded_sound(filename: str, data_base64: str) -> str:
    safe_name = _sanitize_filename(filename)
    try:
        raw = base64.b64decode(data_base64 or "", validate=True)
    except Exception as exc:
        raise ValueError("Sound data is not valid base64") from exc
    if not raw:
        raise ValueError("Sound file is empty")
    if len(raw) > MAX_SOUND_BYTES:
        raise ValueError(
            f"Sound file is larger than {MAX_SOUND_BYTES // (1024 * 1024)} MiB"
        )
    sound_dir = _get_sound_dir()
    sound_dir.mkdir(parents=True, exist_ok=True)
    path = sound_dir / safe_name
    fd, tmp = tempfile.mkstemp(prefix=".sound-", suffix=path.suffix, dir=sound_dir)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(raw)
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            try:
                os.remove(tmp)
            except OSError:
                pass
    return safe_name


def delete_uploaded_sound(name: str) -> bool:
    name = (name or "").strip()
    if not name or name == DEFAULT_SOUND:
        raise ValueError("The built-in sound cannot be removed")
    if os.path.basename(name) != name:
        raise ValueError("Invalid sound name")
    path = _get_sound_dir() / name
    if not path.is_file():
        return False
    path.unlink()
    data = _read_config()
    settings = _coerce(data.get("notifications"))
    if settings.get("sound") == name:
        data["notifications"] = {"enabled": settings["enabled"], "sound": DEFAULT_SOUND}
        _write_config(data)
    return True


def _generate_default_wav(path: Path) -> None:
    """Write a loud three-note chime (G6-C7-G7-ish) with a short attack/release."""
    sample_rate = 22050
    notes = ((1046.5, 0.16), (1318.5, 0.16), (1568.0, 0.28))
    gap_samples = int(sample_rate * 0.04)
    attack = max(1, int(sample_rate * 0.008))
    release = max(1, int(sample_rate * 0.05))
    frames: List[int] = []
    for frequency, duration in notes:
        count = int(sample_rate * duration)
        for index in range(count):
            envelope = 1.0
            if index < attack:
                envelope = index / attack
            elif index > count - release:
                envelope = max(0.0, (count - index) / release)
            sample = 0.95 * envelope * math.sin(2.0 * math.pi * frequency * index / sample_rate)
            frames.append(int(max(-1.0, min(1.0, sample)) * 32767))
        frames.extend([0] * gap_samples)

    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".default-", suffix=".wav", dir=path.parent)
    os.close(fd)
    try:
        with wave.open(tmp, "wb") as writer:
            writer.setnchannels(1)
            writer.setsampwidth(2)
            writer.setframerate(sample_rate)
            writer.writeframes(struct.pack("<" + "h" * len(frames), *frames))
        os.replace(tmp, path)
    finally:
        try:
            if os.path.exists(tmp):
                os.remove(tmp)
        except OSError:
            pass


def default_sound_path() -> Path:
    path = _get_sound_dir() / "default.wav"
    if not path.is_file() or path.stat().st_size < 1000:
        _generate_default_wav(path)
    return path


def resolve_sound_path(sound: Optional[str] = None) -> Path:
    settings = _coerce(_read_config().get("notifications"))
    chosen = (sound or settings.get("sound") or DEFAULT_SOUND).strip()
    if chosen == DEFAULT_SOUND or not chosen:
        return default_sound_path()
    path = _get_sound_dir() / os.path.basename(chosen)
    if path.is_file() and path.suffix.lower() in ALLOWED_EXTENSIONS:
        return path
    return default_sound_path()


def _player_command(path: Path) -> Optional[List[str]]:
    if sys.platform == "darwin":
        exe = shutil.which("afplay")
        return [exe, str(path)] if exe else None
    if os.name == "nt":
        return None
    ext = path.suffix.lower()
    candidates: List[tuple[str, List[str]]] = []
    if ext == ".wav":
        candidates.extend([
            ("paplay", ["paplay", str(path)]),
            ("pw-play", ["pw-play", str(path)]),
            ("aplay", ["aplay", "-q", str(path)]),
        ])
    candidates.extend([
        ("ffplay", ["ffplay", "-nodisp", "-autoexit", "-loglevel", "quiet", str(path)]),
        ("mpv", ["mpv", "--no-video", "--really-quiet", str(path)]),
        ("pw-play", ["pw-play", str(path)]),
        ("paplay", ["paplay", str(path)]),
    ])
    for executable, command in candidates:
        if shutil.which(executable):
            return command
    return None


def _play_path(path: Path) -> None:
    try:
        if os.name == "nt":
            if path.suffix.lower() == ".wav":
                import winsound

                winsound.PlaySound(str(path), winsound.SND_FILENAME)
                return
            for executable, command in (
                ("ffplay", ["ffplay", "-nodisp", "-autoexit", "-loglevel", "quiet", str(path)]),
                ("mpv", ["mpv", "--no-video", "--really-quiet", str(path)]),
            ):
                if shutil.which(executable):
                    subprocess.run(
                        command,
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                        timeout=15,
                    )
                    return
            return
        command = _player_command(path)
        if not command:
            return
        subprocess.run(
            command,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=15,
        )
    except Exception:
        pass


def _start_play(path: Path) -> None:
    threading.Thread(
        target=_play_path,
        args=(path,),
        daemon=True,
        name="key-router-notify",
    ).start()


def play(sound: Optional[str] = None, force: bool = False) -> bool:
    """Play a sound; non-forced calls are debounced so retries do not stack."""
    global _last_played
    if not force:
        with _play_lock:
            now = time.monotonic()
            if now - _last_played < PLAY_DEBOUNCE_SEC:
                return False
            _last_played = now
    path = resolve_sound_path(sound)
    _start_play(path)
    return True


def notify_agent_done(source: str = "") -> bool:
    """Called by ingresses when a client turn finished without more tool calls."""
    settings = get_settings()
    if not settings.get("enabled", True):
        return False
    return play(settings.get("sound"))
