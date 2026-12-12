"""The playground: a chat that draws pictures.

A place to try things before they go into a video: the same prompt drawn by
two models side by side, a picture style tried on a sentence, a picture
changed by a follow-up message ("make it night"). Nothing here belongs to a
video; a chat is kept in ``storage/playground/<chat id>/`` as ``chat.json``
and its pictures.

How a message is drawn
----------------------
* A message without a picture is drawn from its words, wrapped in the chosen
  picture style exactly as a scene's prompt is (``material._openai_image_
  prompt``), so what works here works in a video.
* A message with a picture (one drawn earlier in the chat, or one of the
  user's own) changes that picture: the words are the instruction, sent as
  they are (``follow: "picture"``).
* One picture is drawn per chosen model, so models are compared on the same
  words. What was sent is kept with every picture.

Pictures are drawn one at a time by one worker: the image server draws one
at a time anyway, and it shares its graphics card with everything else.
Google's models are charged per picture, so a message that uses one must say
the charge is accepted (``confirm_charge``), every time.
"""

from __future__ import annotations

import base64
import io
import json
import os
import queue
import re
import shutil
import threading
import time
import warnings
from typing import Any, Optional

import requests
from loguru import logger
from PIL import Image

from app.models import image_style as image_style_model
from app.models.schema import VideoAspect
from app.services import material
from app.utils import utils

ID = re.compile(r"^[a-f0-9]{8,32}$")
PICTURE = re.compile(r"^[a-f0-9]{8,32}\.png$")

ASPECTS = (("16:9", "Landscape 16:9"), ("9:16", "Portrait 9:16"), ("1:1", "Square 1:1"))

MAX_PROMPT = 4000
MAX_MODELS = 4
MAX_UPLOAD_BYTES = 16 * 1024 * 1024
#: The longest side of a picture sent to be changed.
MAX_SENT_EDGE = 2048

WAITING, DRAWING, DONE, FAILED = "waiting", "drawing", "done", "failed"


class PlaygroundError(ValueError):
    """Something the user can act on; the message says what."""


# ---------------------------------------------------------------------------
# what the page offers
# ---------------------------------------------------------------------------


def _style_label(style: image_style_model.ImageStyle) -> str:
    """The preset's name as the new-video form shows it."""
    key = str(style.label_key or "")
    if key.startswith("Image Style "):
        return key[len("Image Style "):]
    return style.style_id.replace("_", " ").capitalize()


def image_server() -> dict:
    """Whether the local image server answers. When it does not, only the
    model named in config.toml can be listed (the server is what says which
    others it draws), and the page says so."""
    from app.config import config

    base_url = str(config.app.get("openai_image_base_url", "") or "").strip()
    if not base_url:
        return {"url": "", "running": False}
    root = re.sub(r"/v1/?$", "", base_url.rstrip("/"))
    try:
        running = requests.get(f"{root}/health", timeout=2.0).ok
    except Exception:  # noqa: BLE001 - not answering is the answer
        running = False
    return {"url": root, "running": running}


def options() -> dict:
    """The models, picture styles and formats the page offers."""
    models = [
        {**one, "paid": material.is_google_model(one["id"])}
        for one in material.image_model_options()
    ]
    return {
        "models": models,
        "image_server": image_server(),
        "default_model": material.configured_image_model()
        or (models[0]["id"] if models else ""),
        "styles": [
            {"id": style.style_id, "label": _style_label(style),
             "template": style.template}
            for style in image_style_model.IMAGE_STYLE_PRESETS
        ],
        "aspects": [{"id": value, "label": label} for value, label in ASPECTS],
        "max_models": MAX_MODELS,
    }


# ---------------------------------------------------------------------------
# chats on disk
# ---------------------------------------------------------------------------

_LOCK = threading.RLock()


def _root() -> str:
    return utils.storage_dir("playground", create=True)


def _folder(chat_id: str) -> str:
    if not ID.match(str(chat_id or "")):
        raise PlaygroundError("that chat does not exist")
    return os.path.join(_root(), chat_id)


def _new_id() -> str:
    return utils.get_uuid(remove_hyphen=True)[:16]


def _read(chat_id: str) -> dict:
    try:
        with open(os.path.join(_folder(chat_id), "chat.json"), "r",
                  encoding="utf-8") as handle:
            chat = json.load(handle)
    except (OSError, ValueError) as exc:
        raise PlaygroundError("that chat does not exist") from exc
    if not isinstance(chat, dict):
        raise PlaygroundError("that chat does not exist")
    return chat


def _write(chat: dict) -> None:
    folder = _folder(chat["id"])
    os.makedirs(folder, exist_ok=True)
    chat["updated"] = int(time.time())
    path = os.path.join(folder, "chat.json")
    temporary = f"{path}.tmp"
    with open(temporary, "w", encoding="utf-8") as handle:
        json.dump(chat, handle, ensure_ascii=False, indent=1)
    os.replace(temporary, path)


def _results(chat: dict):
    for message in chat.get("messages", []):
        for result in message.get("results", []):
            yield message, result


def _settle(chat: dict) -> bool:
    """A picture still "waiting" or "drawing" that no worker holds was cut
    off (the app was restarted): say so instead of waiting for ever."""
    changed = False
    for _, result in _results(chat):
        if result.get("status") in (WAITING, DRAWING) and result["id"] not in _PENDING:
            result["status"] = FAILED
            result["error"] = "The app was restarted before this picture was drawn."
            changed = True
    return changed


def new_chat() -> dict:
    with _LOCK:
        chat = {"id": _new_id(), "title": "", "created": int(time.time()),
                "messages": []}
        _write(chat)
        return chat


def chat(chat_id: str) -> dict:
    with _LOCK:
        found = _read(chat_id)
        if _settle(found):
            _write(found)
        return found


def chats() -> list[dict]:
    """Every chat, newest first: id, title, when, and how many pictures."""
    rows = []
    with _LOCK:
        try:
            names = os.listdir(_root())
        except OSError:
            names = []
        for name in names:
            if not ID.match(name):
                continue
            try:
                found = _read(name)
            except PlaygroundError:
                continue
            done = [r for _, r in _results(found) if r.get("status") == DONE]
            rows.append({
                "id": found["id"],
                "title": found.get("title") or "New chat",
                "updated": found.get("updated", 0),
                "pictures": len(done),
                "cover": done[-1]["picture"] if done else "",
            })
    return sorted(rows, key=lambda row: row["updated"], reverse=True)


def delete_chat(chat_id: str) -> None:
    with _LOCK:
        folder = _folder(chat_id)
        found = _read(chat_id)
        if any(r["id"] in _PENDING for _, r in _results(found)):
            raise PlaygroundError(
                "a picture of this chat is still being drawn; wait for it first"
            )
        shutil.rmtree(folder, ignore_errors=True)


def picture_file(chat_id: str, name: str) -> str:
    if not PICTURE.match(str(name or "")):
        raise PlaygroundError("that picture does not exist")
    path = os.path.join(_folder(chat_id), name)
    if not os.path.isfile(path):
        raise PlaygroundError("that picture does not exist")
    return path


# ---------------------------------------------------------------------------
# a message
# ---------------------------------------------------------------------------


def _template(style: str, template: str) -> str:
    """The picture style a message asked for: a preset's id, or the user's
    own wording (which must say where the prompt goes, ``{term}``)."""
    own = str(template or "").strip()
    if own:
        if "{term}" not in own:
            raise PlaygroundError(
                "your own style has to say where the prompt goes: put {term} in it"
            )
        return own
    chosen = str(style or "").strip()
    if not chosen:
        return ""
    preset = image_style_model.get_image_style(chosen)
    if preset is None:
        raise PlaygroundError("that picture style is not one of the presets")
    return preset.template


def sent_prompt(prompt: str, template: str, *, changing: bool) -> str:
    """The words a model is sent. A picture being changed takes them as they
    are: they are an instruction, not a description to dress in a style."""
    if changing or not template:
        return prompt
    # ``current_template`` of an empty setting falls back to config.toml's
    # style; a template is always given here, so the chat's choice is used.
    return material._openai_image_prompt(prompt, template)


def _keep_upload(folder: str, upload: str) -> str:
    """Save a picture of the user's own into the chat. Returns its name."""
    text = str(upload or "")
    if text.startswith("data:"):
        text = text.split(",", 1)[-1]
    try:
        raw = base64.b64decode(text, validate=False)
    except Exception as exc:  # noqa: BLE001
        raise PlaygroundError("that file could not be read") from exc
    if not raw or len(raw) > MAX_UPLOAD_BYTES:
        raise PlaygroundError("that picture is empty or larger than 16 MB")
    name = f"{_new_id()}.png"
    _save_png(raw, os.path.join(folder, name))
    return name


def _save_png(raw: bytes, path: str) -> tuple[int, int]:
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error", Image.DecompressionBombWarning)
            image = Image.open(io.BytesIO(raw))
            if image.width * image.height > material.OPENAI_IMAGE_MAX_PIXELS:
                raise ValueError("it is too large")
            image.load()
    except Exception as exc:  # noqa: BLE001 - whatever it is, it is no picture
        raise PlaygroundError(f"that is not a usable picture: {exc}") from exc
    with image:
        frame = image.convert("RGB")
        temporary = f"{path}.tmp"
        frame.save(temporary, format="PNG")
        os.replace(temporary, path)
        return frame.width, frame.height


def _picture_b64(path: str) -> str:
    """A picture as it is sent to be changed: no larger than it needs to be."""
    with Image.open(path) as image:
        frame = image.convert("RGB")
        frame.thumbnail((MAX_SENT_EDGE, MAX_SENT_EDGE), Image.LANCZOS)
        buffer = io.BytesIO()
        frame.save(buffer, format="PNG")
    return base64.b64encode(buffer.getvalue()).decode("ascii")


def send(
    chat_id: str,
    prompt: str,
    *,
    models: Any = None,
    style: str = "",
    template: str = "",
    aspect: str = "16:9",
    from_picture: str = "",
    upload: str = "",
    confirm_charge: bool = False,
) -> dict:
    """Add a message to a chat and queue one picture per model. Returns the
    chat as it is now; the pictures arrive as they are drawn."""
    text = str(prompt or "").strip()
    if not text:
        raise PlaygroundError("write what the picture should show")
    if len(text) > MAX_PROMPT:
        raise PlaygroundError(f"that is longer than {MAX_PROMPT} characters")

    offered = [one["id"] for one in material.image_model_options()]
    wanted = [str(one).strip() for one in (models or []) if str(one).strip()]
    wanted = list(dict.fromkeys(wanted)) or [material.configured_image_model()]
    wanted = [one for one in wanted if one]
    if not wanted:
        raise PlaygroundError("choose a model to draw with")
    if len(wanted) > MAX_MODELS:
        raise PlaygroundError(f"choose at most {MAX_MODELS} models at a time")
    unknown = [one for one in wanted if one not in offered]
    if unknown:
        raise PlaygroundError(f"{unknown[0]} is not a model this app can draw with now")
    if any(material.is_google_model(one) for one in wanted) and confirm_charge is not True:
        raise PlaygroundError(
            "Google's models are charged per picture; tick the box that says "
            "you accept the charge"
        )
    try:
        shape = VideoAspect(str(aspect or "16:9"))
    except ValueError as exc:
        raise PlaygroundError("that format is not 16:9, 9:16 or 1:1") from exc
    used_template = _template(style, template)

    with _LOCK:
        found = _read(chat_id)
        folder = _folder(chat_id)
        source = ""
        if str(upload or "").strip():
            source = _keep_upload(folder, upload)
        elif str(from_picture or "").strip():
            picture_file(chat_id, from_picture)  # it has to be this chat's
            source = from_picture
        changing = bool(source)
        message = {
            "id": _new_id(),
            "at": int(time.time()),
            "prompt": text,
            "style": "" if changing else str(style or "").strip(),
            "own_style": "" if changing else str(template or "").strip(),
            "aspect": shape.value,
            "from": source,
            "uploaded": bool(str(upload or "").strip()),
            "results": [
                {"id": _new_id(), "model": model, "status": WAITING,
                 "picture": "", "error": "", "seconds": None,
                 "sent": sent_prompt(text, used_template, changing=changing)}
                for model in wanted
            ],
        }
        found.setdefault("messages", []).append(message)
        if not found.get("title"):
            found["title"] = text[:60]
        for result in message["results"]:
            _PENDING.add(result["id"])
        _write(found)
    for result in message["results"]:
        _enqueue((chat_id, message["id"], result["id"]))
    return found


# ---------------------------------------------------------------------------
# drawing
# ---------------------------------------------------------------------------

#: Pictures queued or being drawn by this process.
_PENDING: set = set()
_QUEUE: "queue.Queue[tuple]" = queue.Queue()
_WORKER: Optional[threading.Thread] = None


def _enqueue(job: tuple) -> None:
    global _WORKER
    _QUEUE.put(job)
    with _LOCK:
        if _WORKER is None or not _WORKER.is_alive():
            _WORKER = threading.Thread(target=_work, name="playground", daemon=True)
            _WORKER.start()


def _work() -> None:
    while True:
        try:
            job = _QUEUE.get(timeout=30)
        except queue.Empty:
            return
        try:
            draw(*job)
        except Exception as exc:  # noqa: BLE001 - one picture must not stop the rest
            logger.exception(f"playground picture failed: {exc}")


def _update(chat_id: str, result_id: str, **changes) -> Optional[tuple]:
    with _LOCK:
        try:
            found = _read(chat_id)
        except PlaygroundError:
            return None  # the chat was deleted meanwhile
        for message, result in _results(found):
            if result["id"] == result_id:
                result.update(changes)
                _write(found)
                return message, result
    return None


def _request(model: str, prompt: str, size: str, image_b64: str) -> bytes:
    """One picture from a model. Raises ``PlaygroundError`` with the reason."""
    with material.drawing_with(model):
        try:
            endpoint, chosen = material._openai_image_endpoint()
        except ValueError as exc:
            raise PlaygroundError(
                "the image server is not set up (openai_image_base_url and "
                "openai_image_model in config.toml)"
            ) from exc
    payload = {"model": chosen, "prompt": prompt, "n": 1, "size": size}
    if image_b64:
        payload["image"] = image_b64
        payload["follow"] = "picture"
    try:
        data, detail = material._request_openai_image(endpoint, payload)
    except material.OpenAIImagePaidResultError as exc:
        cause = exc.__cause__
        if isinstance(cause, (requests.exceptions.ConnectionError,
                              requests.exceptions.ConnectTimeout)):
            raise PlaygroundError(
                f"the image server at {endpoint} is not answering; start it "
                "and try again"
            ) from exc
        raise PlaygroundError(str(exc)) from exc
    if data is None:
        raise PlaygroundError(detail or "the model did not return a picture")
    return data


def draw(chat_id: str, message_id: str, result_id: str) -> None:
    """Draw one queued picture and write how it went into the chat."""
    try:
        held = _update(chat_id, result_id, status=DRAWING)
        if held is None:
            return
        message, result = held
        started = time.time()
        try:
            source = ""
            if message.get("from"):
                source = _picture_b64(picture_file(chat_id, message["from"]))
            size = material._openai_image_size(VideoAspect(message["aspect"]))
            raw = _request(result["model"], result["sent"], size, source)
            name = f"{result_id}.png"
            width, height = _save_png(raw, os.path.join(_folder(chat_id), name))
        except PlaygroundError as exc:
            _update(chat_id, result_id, status=FAILED, error=str(exc),
                    seconds=round(time.time() - started, 1))
            return
        except Exception as exc:  # noqa: BLE001 - shown to the user, never raised
            logger.exception(f"playground picture {result_id} failed")
            _update(chat_id, result_id, status=FAILED,
                    error=f"{type(exc).__name__}: {exc}",
                    seconds=round(time.time() - started, 1))
            return
        # FLUX 3 is sent a full scene caption written from the prompt; the
        # card shows it, since it is what decided the picture.
        from app.services import flux3_image

        written = (flux3_image.last_caption()
                   if flux3_image.is_flux3_model(result["model"]) else "")
        _update(chat_id, result_id, status=DONE, picture=name, width=width,
                height=height, seconds=round(time.time() - started, 1),
                caption=written)
    finally:
        _PENDING.discard(result_id)
