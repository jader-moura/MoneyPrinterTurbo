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
import re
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
#: What a voice can be made to speak: (tag, label, Qwen's language, accent).
#: Qwen has one Portuguese and one Spanish; the region is said to it in
#: words when a voice is made from a description (the accent), and a voice
#: copied from a recording speaks as the recording does.
LOCALES = (
    ("en-US", "English (US)", "english", "an American English accent"),
    ("en-GB", "English (UK)", "english", "a British English accent"),
    ("pt-BR", "Portuguese (Brazil)", "portuguese", "a Brazilian Portuguese accent"),
    ("pt-PT", "Portuguese (Portugal)", "portuguese",
     "a European Portuguese accent, from Portugal"),
    ("es-ES", "Spanish (Spain)", "spanish", "a Castilian Spanish accent, from Spain"),
    ("es-MX", "Spanish (Latin America)", "spanish", "a Latin American Spanish accent"),
    ("fr-FR", "French", "french", ""),
    ("de-DE", "German", "german", ""),
    ("it-IT", "Italian", "italian", ""),
    ("ru-RU", "Russian", "russian", ""),
    ("ja-JP", "Japanese", "japanese", ""),
    ("ko-KR", "Korean", "korean", ""),
    ("zh-CN", "Chinese (Mandarin)", "chinese", ""),
)
_BY_LOCALE = {row[0].lower(): row for row in LOCALES}

#: The choices in the editor, by tag.
LANGUAGES = tuple((tag, label) for tag, label, _, _ in LOCALES)

#: Words that already say the region; the accent is not added over them.
_REGION_WORDS = ("brazil", "brasil", "portugal", "lisbon", "british", "england",
                 "london", "american", "usa", "spain", "castil", "madrid",
                 "latin", "mexic", "argentin", "colombia", "accent")

#: The same languages by their two-letter codes (``LANGUAGE_NAMES`` in voice).
LANGUAGE_CODES = {
    "en": "english", "pt": "portuguese", "es": "spanish", "fr": "french",
    "de": "german", "it": "italian", "ru": "russian", "ja": "japanese",
    "ko": "korean", "zh": "chinese",
}


def qwen_language(tag: str) -> str:
    """Qwen's own name for the language of ``pt-BR`` (or of ``pt``)."""
    tag = str(tag or "").strip().lower()
    row = _BY_LOCALE.get(tag)
    if row:
        return row[2]
    if tag in LANGUAGE_CODES.values():
        return tag
    return LANGUAGE_CODES.get(tag.split("-")[0], "auto")


def voice_language(meta: dict) -> str:
    """The language a voice speaks, as kept: ``pt-BR`` when it was chosen,
    ``pt`` when Whisper heard it, from Qwen's ``portuguese`` for a voice
    made before there was a choice; ``""`` when unknown."""
    value = str(meta.get("language") or "").strip()
    lowered = value.lower()
    if lowered in _BY_LOCALE:
        return _BY_LOCALE[lowered][0]
    for code, name in LANGUAGE_CODES.items():
        if lowered == name:
            return code
    return lowered.split("-")[0] if re.fullmatch(r"[a-z]{2,3}(-\w+)?", lowered) else ""


def language_label(tag: str) -> str:
    """``pt-BR`` -> ``Portuguese (Brazil)``; ``pt`` -> ``Portuguese``."""
    row = _BY_LOCALE.get(str(tag or "").lower())
    if row:
        return row[1]
    from app.services import voice as voice_service  # voice imports this module
    return voice_service.language_label(tag) if tag else ""


def with_accent(description: str, tag: str) -> str:
    """The description, with the region's accent said when it is not yet."""
    row = _BY_LOCALE.get(str(tag or "").lower())
    accent = row[3] if row else ""
    text = description.strip()
    if not accent or any(word in text.lower() for word in _REGION_WORDS):
        return text
    return f"{text.rstrip('.')}. Speaks with {accent}."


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
        found.append(_described(meta, path.name))
    return sorted(found, key=lambda m: m["name"].lower())


def _described(meta: dict, name: str = "") -> dict:
    """A voice as the editor shows it: its id, and its language by name."""
    if name:
        meta["name"] = name
    meta["id"] = voice_id(meta)
    meta["language"] = voice_language(meta)
    meta["language_label"] = language_label(meta["language"])
    return meta


def language_of(voice_name: str) -> str:
    """The two-letter language of a voice (``pt``), to group voices by in
    the lists; ``""`` when it is not known."""
    if not is_voice(voice_name):
        return ""
    wanted = server_voice(voice_name).lower()
    for meta in list_voices():
        if meta["name"].lower() == wanted:
            return meta["language"].split("-")[0]
    return ""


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


def set_language(name: str, language: str) -> dict:
    """Say which language a voice speaks (``pt-BR``). Kept in its folder,
    here like deleting: it needs no model."""
    tag = _tag(language)
    if not tag:
        raise Qwen3Error(f"{language!r} is not one of the languages to choose from")
    folder = _voice_folder(name)
    path = folder / "voice.json"
    try:
        meta = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise Qwen3Error(f"the voice {folder.name} could not be read: {exc}") from exc
    meta["language"] = tag
    path.write_text(json.dumps(meta, indent=2, ensure_ascii=False), encoding="utf-8")
    return _described(meta, folder.name)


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
                         transcript: str = "", language: str = "") -> dict:
    """``language``: what the voice speaks (``pt-BR``); it also tells Whisper
    what to listen for. Empty: whatever Whisper hears."""
    answer = _ask("POST", "/voices/recording",
                  files={"file": (filename or "recording", data)},
                  data={"name": name, "gender": gender, "transcript": transcript,
                        "language": _tag(language)})
    return _described(answer.json())


def _tag(language: str) -> str:
    row = _BY_LOCALE.get(str(language or "").strip().lower())
    return row[0] if row else ""


def design_voice(description: str, text: str, language: str) -> dict:
    """A try at a voice from words; ``language`` (``pt-BR``) is what it
    speaks, its region said to Qwen as an accent."""
    return _ask("POST", "/voices/design", json={
        "description": with_accent(description, language), "text": text,
        "language": qwen_language(language), "locale": _tag(language),
    }).json()


def draft_audio(draft: str) -> bytes:
    return _ask("GET", f"/voices/design/{draft}", timeout=30).content


def keep_draft(draft: str, name: str, gender: str) -> dict:
    meta = _ask("POST", f"/voices/design/{draft}/keep",
                json={"name": name, "gender": gender}, timeout=30).json()
    return _described(meta)
