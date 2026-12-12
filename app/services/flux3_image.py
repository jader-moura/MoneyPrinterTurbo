"""FLUX 3 Image Klein as one more model pictures can be drawn with.

It has a server of its own (``local_services/flux3/server.py``, set with
``flux3_image_base_url``) because it needs a newer Python than the image
server's. Two things differ from the other local models:

* It is trained on full scene captions; a short prompt sent as typed gives a
  generic picture. So the app's language model writes the caption first, with
  Black Forest Labs' own instructions for that job (``/prompts`` on the
  server). When that fails the prompt is sent as it is, and the log says so.
* The two image servers do not fit in this machine's memory together, so each
  is asked to drop its model before the other draws.
"""

import base64
import re
import threading
from math import gcd

import requests
from loguru import logger

from app.config import config

MODEL = "flux3-klein"
LABEL = "FLUX 3 Klein"
CONNECT_TIMEOUT = 5
DRAW_TIMEOUT = (CONNECT_TIMEOUT, 900)
UNLOAD_TIMEOUT = (2, 180)
MAX_CAPTION = 6000

_PROMPTS: dict = {}
_CAPTIONS: dict = {}
_CAPTIONS_KEPT = 200
_LOCAL = threading.local()


def base_url() -> str:
    return str(config.app.get("flux3_image_base_url", "") or "").strip()


def _root(url: str) -> str:
    return re.sub(r"/v1/?$", "", url.rstrip("/"))


def is_flux3_model(model) -> bool:
    return str(model or "").strip() == MODEL


def models() -> list[str]:
    """Offered whenever its server is set up, running or not: a picture asked
    of a stopped server fails with what to start."""
    return [MODEL] if base_url() else []


def last_caption() -> str:
    """The caption the last picture drawn on this thread was sent with."""
    return getattr(_LOCAL, "caption", "")


def _instructions() -> str:
    if "t2i" not in _PROMPTS:
        answer = requests.get(f"{_root(base_url())}/prompts", timeout=(CONNECT_TIMEOUT, 60))
        answer.raise_for_status()
        text = answer.json().get("t2i")
        if not isinstance(text, str) or not text.strip():
            raise ValueError("the FLUX 3 server returned no instructions")
        _PROMPTS["t2i"] = text.strip()
    return _PROMPTS["t2i"]


def _canvas(size: str) -> str:
    try:
        width, height = (int(part) for part in str(size).lower().split("x"))
        shared = gcd(width, height) or 1
        return f"{width // shared}:{height // shared}"
    except Exception:  # noqa: BLE001 - the line is optional
        return ""


def caption(prompt: str, size: str = "") -> str:
    """``prompt`` as the full scene caption the model takes, written by the
    app's language model. The same prompt and shape give the same caption, so
    a picture drawn again differs by its seed and not by its wording."""
    key = (prompt, _canvas(size))
    if key in _CAPTIONS:
        return _CAPTIONS[key]
    from app.services import llm

    try:
        canvas = f"TARGET CANVAS: {key[1]}\n" if key[1] else ""
        written = llm._generate_response(
            f"{_instructions()}\n\nThe user's request:\n{canvas}{prompt}",
            without_thinking=True,
        )
        written = str(written or "").strip().strip('"').strip()
        if not written or written.lower().startswith("error"):
            raise ValueError(written[:200] or "the language model returned nothing")
    except Exception as exc:  # noqa: BLE001 - a plain prompt still draws
        logger.warning(
            "FLUX 3: the caption could not be written, so the prompt is sent as "
            f"typed (expect a plainer picture): {type(exc).__name__}: {str(exc)[:200]}"
        )
        return prompt
    written = written[:MAX_CAPTION]
    if len(_CAPTIONS) >= _CAPTIONS_KEPT:
        _CAPTIONS.pop(next(iter(_CAPTIONS)))
    _CAPTIONS[key] = written
    return written


def _free_the_card() -> None:
    """Have the language model and the other image server drop their models:
    FLUX 3 needs most of the card and about 20 GB of host memory."""
    from app.services import llm

    try:
        llm.unload_ollama_model()
    except Exception as exc:  # noqa: BLE001 - best effort
        logger.debug(f"FLUX 3: Ollama was not unloaded: {exc}")
    other = str(config.app.get("openai_image_base_url", "") or "").strip()
    if not other:
        return
    try:
        state = requests.get(f"{_root(other)}/health", timeout=2).json()
        if isinstance(state, dict) and state.get("resident"):
            requests.post(f"{_root(other)}/unload", json={}, timeout=UNLOAD_TIMEOUT)
    except Exception as exc:  # noqa: BLE001 - a stopped server holds nothing
        logger.debug(f"FLUX 3: the image server was not asked to unload: {exc}")


def release() -> None:
    """Have the FLUX 3 server drop its model, before the other server draws.
    Costs nothing when it is not set up, not running or holds no model."""
    url = base_url()
    if not url:
        return
    try:
        state = requests.get(f"{_root(url)}/health", timeout=2).json()
        if isinstance(state, dict) and state.get("resident"):
            requests.post(f"{_root(url)}/unload", json={}, timeout=UNLOAD_TIMEOUT)
    except Exception:  # noqa: BLE001 - a stopped server holds nothing
        pass


def request(payload: dict) -> tuple[bytes | None, str]:
    """One picture from FLUX 3: ``(bytes, "")`` or ``(None, why not)``."""
    url = base_url()
    if not url:
        return None, "FLUX 3 is not set up (flux3_image_base_url in config.toml)"
    if payload.get("references"):
        return None, (
            "FLUX 3 is not set up to draw with the cast's reference pictures; "
            "choose Qwen-Image-Edit for those"
        )
    prompt = str(payload.get("prompt") or "").strip()
    size = str(payload.get("size") or "")
    changing = bool(payload.get("image"))
    # A change to a picture goes as the instruction: the caption for an edit
    # is written from the picture too, which the language model does not see.
    sent = prompt if changing else caption(prompt, size)
    _LOCAL.caption = "" if sent == prompt else sent
    body = {"model": MODEL, "prompt": sent, "size": size}
    if changing:
        body["image"] = payload["image"]
    _free_the_card()
    try:
        answer = requests.post(f"{_root(url)}/v1/images/generations", json=body,
                               timeout=DRAW_TIMEOUT)
    except (requests.exceptions.ConnectionError, requests.exceptions.ConnectTimeout):
        return None, (
            f"the FLUX 3 server at {_root(url)} is not answering; start it "
            "(local_services/flux3/server.py) and try again"
        )
    except Exception as exc:  # noqa: BLE001 - local and free: reported, not raised
        return None, f"the FLUX 3 server did not finish: {type(exc).__name__}"
    try:
        data = answer.json()
    except Exception:  # noqa: BLE001
        return None, f"the FLUX 3 server answered HTTP {answer.status_code} without JSON"
    if answer.status_code >= 400:
        error = data.get("error") if isinstance(data, dict) else None
        if isinstance(error, dict):
            error = error.get("message")
        return None, f"FLUX 3: {str(error or answer.status_code)[:400]}"
    try:
        return base64.b64decode(data["data"][0]["b64_json"]), ""
    except Exception:  # noqa: BLE001
        return None, "the FLUX 3 server returned no picture"
