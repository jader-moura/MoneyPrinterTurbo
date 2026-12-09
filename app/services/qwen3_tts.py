"""Qwen3-TTS on this computer: its server, and the voices made for it.

The server (``local_services/qwen3tts/server.py``) runs from its own virtual
environment. Like Chatterbox it only runs while it is needed: it is started
for a narration or a voice being made, and

- after a video's narration it is stopped at once, so the picture and video
  models that come next have the whole graphics card;
- after a preview, or making a voice, it stays for ``idle_exit`` seconds
  (it exits on its own), so trying a few lines does not load the model each
  time.

A voice is a folder under ``local_services/qwen3tts/voices``: a reference
recording and what it says. The list is read from those folders, so showing
the voices never starts the server.

Settings, all optional, under ``[qwen3_tts]`` in config.toml: ``base_url``
(default ``http://127.0.0.1:4125/v1``), ``python`` (the server's interpreter),
``idle_exit`` and ``start_timeout`` in seconds, ``timeout`` for one request.
"""

import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import BinaryIO, Optional
from urllib.parse import urlparse

import requests
from loguru import logger

from app.config import config
from app.utils import utils

PREFIX = "qwen3:"
DEFAULT_BASE_URL = "http://127.0.0.1:4125/v1"
DEFAULT_IDLE_EXIT = 180
DEFAULT_START_TIMEOUT = 300
# Qwen records about three times slower than it speaks here: a 1000-character
# piece is a minute of speech and three of recording.
DEFAULT_TIMEOUT = 900
MAX_REQUEST_CHARS = 1000
POLL_SECONDS = 1
LANGUAGES = (
    ("english", "English"), ("portuguese", "Portuguese"), ("spanish", "Spanish"),
    ("french", "French"), ("german", "German"), ("italian", "Italian"),
    ("russian", "Russian"), ("japanese", "Japanese"), ("korean", "Korean"),
    ("chinese", "Chinese"),
)

#: The same languages by their two-letter codes (``LANGUAGE_NAMES`` in voice).
LANGUAGE_CODES = {
    "en": "english", "pt": "portuguese", "es": "spanish", "fr": "french",
    "de": "german", "it": "italian", "ru": "russian", "ja": "japanese",
    "ko": "korean", "zh": "chinese",
}


def speaks(code: str) -> bool:
    """Whether Qwen3-TTS can narrate in the language with this code."""
    return str(code or "").strip().lower().split("-")[0] in LANGUAGE_CODES

_start_lock = threading.Lock()


class Qwen3Error(Exception):
    """Something to tell the person, in words they can act on."""


def _settings():
    return getattr(config, "qwen3_tts", None) or {}


def _number(key: str, default: float) -> float:
    try:
        return float(_settings().get(key, default))
    except (TypeError, ValueError):
        return float(default)


def service_dir() -> Path:
    return Path(utils.root_dir()) / "local_services" / "qwen3tts"


def voices_dir() -> Path:
    return Path(str(_settings().get("voices_dir", "") or "") or service_dir() / "voices")


def base_url() -> str:
    """The OpenAI-style root the narration is sent to (ends with /v1)."""
    return (str(_settings().get("base_url", "") or "").strip().rstrip("/")
            or DEFAULT_BASE_URL)


def _root() -> str:
    root = base_url()
    return root[: -len("/v1")] if root.endswith("/v1") else root


def request_timeout() -> float:
    return _number("timeout", DEFAULT_TIMEOUT) or DEFAULT_TIMEOUT


# --------------------------------------------------------------------------
# voices
# --------------------------------------------------------------------------

def is_voice(voice_name: Optional[str]) -> bool:
    return (voice_name or "").startswith(PREFIX)


def server_voice(voice_name: str) -> str:
    """``qwen3:Ana-Female`` -> ``Ana``: the name the server knows."""
    name = (voice_name or "")[len(PREFIX):].strip() if is_voice(voice_name) else (voice_name or "")
    if name.endswith(("-Female", "-Male")):
        name = name.rsplit("-", 1)[0]
    return name


def list_voices() -> list[dict]:
    """The saved voices, from their folders, by name."""
    found = []
    folder = voices_dir()
    if not folder.is_dir():
        return found
    for path in folder.iterdir():
        meta_file = path / "voice.json"
        if not meta_file.is_file():
            continue
        try:
            meta = json.loads(meta_file.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            logger.warning(f"qwen3 voice {path.name} has an unreadable voice.json")
            continue
        meta["name"] = path.name
        meta["id"] = voice_id(meta)
        found.append(meta)
    return sorted(found, key=lambda m: m["name"].lower())


def voice_id(meta: dict) -> str:
    """The name the voice is chosen by: the -Female/-Male ending is what
    the voice lists read the gender from."""
    gender = meta.get("gender") or ""
    return f"{PREFIX}{meta['name']}" + (f"-{gender}" if gender in ("Female", "Male") else "")


def voice_names() -> list[str]:
    return [meta["id"] for meta in list_voices()]


def _voice_folder(name: str) -> Path:
    wanted = server_voice(name).lower()
    for meta in list_voices():
        if meta["name"].lower() == wanted:
            return voices_dir() / meta["name"]
    raise Qwen3Error(f"there is no Qwen3-TTS voice called {server_voice(name)!r}")


def reference_file(name: str) -> Path:
    path = _voice_folder(name) / "reference.wav"
    if not path.is_file():
        raise Qwen3Error("this voice has lost its recording; make it again")
    return path


def delete_voice(name: str) -> str:
    """Remove a voice. Done here, not by the server, so it needs no model."""
    import shutil

    folder = _voice_folder(name)
    shutil.rmtree(folder)
    logger.info(f"deleted the qwen3 voice {folder.name}")
    return folder.name


# --------------------------------------------------------------------------
# the server
# --------------------------------------------------------------------------

def _is_local() -> bool:
    host = (urlparse(_root()).hostname or "").lower()
    return host in ("127.0.0.1", "localhost", "::1")


def _python() -> str:
    given = str(_settings().get("python", "") or "").strip()
    if given:
        return given
    folder = service_dir() / ".venv"
    for candidate in (folder / "Scripts" / "python.exe", folder / "bin" / "python"):
        if candidate.is_file():
            return str(candidate)
    return ""


def is_ready() -> bool:
    try:
        answer = requests.get(f"{_root()}/health", timeout=3)
        return answer.status_code == 200 and answer.json().get("status") == "healthy"
    except (requests.RequestException, ValueError, AttributeError):
        return False


def ensure_running() -> bool:
    """Have the server answering, starting it if it is on this computer."""
    if is_ready():
        return True
    if not _is_local():
        logger.error(f"the Qwen3-TTS server at {_root()} is not answering")
        return False
    with _start_lock:
        if is_ready():
            return True
        python = _python()
        if not python:
            logger.error("Qwen3-TTS has no virtual environment; see "
                         "local_services/qwen3tts/README.md")
            return False
        port = urlparse(_root()).port or 4125
        log_path = Path(utils.storage_dir("logs", create=True)) / "qwen3tts.log"
        idle = _number("idle_exit", DEFAULT_IDLE_EXIT)
        env = dict(os.environ, HF_HUB_DISABLE_SYMLINKS_WARNING="1",
                   PYTHONIOENCODING="utf-8", QWEN3_TTS_VOICES=str(voices_dir()))
        flags = 0
        if sys.platform == "win32":
            flags = subprocess.CREATE_NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP
        logger.info("starting the Qwen3-TTS server")
        with open(log_path, "ab") as log:
            subprocess.Popen(
                [python, "server.py", "--port", str(port), "--idle-exit", str(idle)],
                cwd=str(service_dir()), env=env, stdout=log, stderr=subprocess.STDOUT,
                stdin=subprocess.DEVNULL, creationflags=flags,
            )
        deadline = time.monotonic() + _number("start_timeout", DEFAULT_START_TIMEOUT)
        while time.monotonic() < deadline:
            if is_ready():
                logger.info("the Qwen3-TTS server is ready")
                return True
            time.sleep(POLL_SECONDS)
    logger.error(f"the Qwen3-TTS server did not start; see {log_path}")
    return False


def release() -> bool:
    """Stop the server, giving its graphics memory back. Never raises.

    Waits until it stops answering, so the stage after the narration finds
    the card free."""
    if not _is_local():
        return False
    try:
        requests.post(f"{_root()}/shutdown", timeout=5)
    except requests.RequestException:
        return False
    deadline = time.monotonic() + 15
    while time.monotonic() < deadline:
        if not is_ready():
            logger.info("stopped the Qwen3-TTS server; the graphics card is free again")
            return True
        time.sleep(0.5)
    logger.warning("the Qwen3-TTS server is still answering after being told to stop")
    return False


def _ask(method: str, path: str, timeout: Optional[float] = None, **kwargs):
    """A request to the server, started if need be. Its refusals come back
    as Qwen3Error with the server's own words."""
    if not ensure_running():
        raise Qwen3Error("the Qwen3-TTS server could not be started; see "
                         "storage/logs/qwen3tts.log")
    try:
        answer = requests.request(method, f"{_root()}{path}",
                                  timeout=timeout or request_timeout(), **kwargs)
    except requests.RequestException as exc:
        raise Qwen3Error(f"the Qwen3-TTS server did not answer ({type(exc).__name__})") from exc
    if answer.status_code >= 400:
        try:
            detail = answer.json().get("detail")
        except ValueError:
            detail = ""
        raise Qwen3Error(str(detail or answer.text[:200] or answer.reason))
    return answer


def voice_from_recording(name: str, gender: str, filename: str, data: BinaryIO,
                         transcript: str = "") -> dict:
    answer = _ask("POST", "/voices/recording",
                  files={"file": (filename or "recording", data)},
                  data={"name": name, "gender": gender, "transcript": transcript})
    meta = answer.json()
    meta["id"] = voice_id(meta)
    return meta


def design_voice(description: str, text: str, language: str) -> dict:
    return _ask("POST", "/voices/design", json={
        "description": description, "text": text, "language": language,
    }).json()


def draft_audio(draft: str) -> bytes:
    return _ask("GET", f"/voices/design/{draft}", timeout=30).content


def keep_draft(draft: str, name: str, gender: str) -> dict:
    meta = _ask("POST", f"/voices/design/{draft}/keep",
                json={"name": name, "gender": gender}, timeout=30).json()
    meta["id"] = voice_id(meta)
    return meta
