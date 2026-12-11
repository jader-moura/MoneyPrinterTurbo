"""The cast of a video: the people, places and things that come back.

Why
---
Every scene is drawn on its own, from its own prompt. The image model has
never seen "Maria" before, so it draws a different woman each time she is in
a scene, a different house each time the story goes home, a different car.
The cast fixes that the way a production does: every person, place or thing
that comes back gets one picture, drawn once and approved, and each scene it
is in is drawn *with* that picture shown to the model. The model that draws
with references (Qwen-Image-Edit-2511 on the local image server) keeps what
they show: the same face, the same clothes, the same house.

How
---
1. **Find.** When the scenes are cut (``task._find_scenes_for_photos``) the
   language model reads the scene prompts and lists who and what comes back,
   what each one looks like, and which scenes show which (``find``). A scene
   plan can name the cast itself (``keep_planned``). The user can add, change
   and remove members, and say which are in a scene.
2. **Draw and approve.** Each member gets a picture of its own: drawn from its
   description in the video's style, drawn again, changed with an instruction
   ("make her hair grey", drawn by the reference model from the picture it
   has), or uploaded. Every new picture has to be approved again.
3. **Only then the scenes.** "Draw the pictures" is refused while a member is
   not approved (``require_approved``). A scene that shows members is drawn
   with their pictures (``references_for``); a scene that shows none is drawn
   as it always was.

Where it lives
--------------
The members in the task's ``script.json`` under ``"cast"``; their pictures in
``<task>/cast/``, named by member and content, so no picture is ever written
over; which members a scene shows on the scene itself (``scene["cast"]``),
so that it moves, is copied and is undone with the scene.
"""

from __future__ import annotations

import base64
import hashlib
import io
import os
import re
import time
import uuid
from typing import Any, Iterable, Optional

from loguru import logger

from app.config import config
from app.services import llm, material, reference_image, scene_manifest, scene_plan
from app.services import task_artifacts
from app.services.scene_manifest import SceneError
from app.utils import utils

#: What a member can be.
KINDS = scene_plan.CAST_KINDS
#: Members one video can have. Each is a picture to draw and approve, so a
#: list longer than this is a chore rather than help.
MOST_MEMBERS = scene_plan.MOST_CAST
#: Members one scene can show. The reference model takes at most three
#: pictures, and each costs the card about as much as the picture drawn.
MOST_PER_SCENE = scene_manifest.MOST_CAST_PER_SCENE
#: Earlier pictures of a member that are kept to go back to.
MOST_EARLIER = 8
#: In ``script.json``.
KEY = "cast"
#: Under the task folder.
FOLDER = "cast"
#: The size each kind is drawn at. OpenAI's own sizes, which the local image
#: server snaps to the nearest it can do (864x1536, 1536x864, 1024x1024): a
#: person stands, a place is wide, a thing is square.
SIZES = {"character": "1024x1536", "place": "1536x1024", "thing": "1024x1024"}
NAME_CHARS = 60
DESCRIPTION_CHARS = 700
INSTRUCTION_CHARS = 400
#: What an id looks like; ids go into file names and addresses.
_ID = re.compile(r"[a-z0-9][a-z0-9-]{0,39}")
#: What a picture's file name looks like: the member, then the content.
_FILE = re.compile(r"[a-z0-9][a-z0-9-]{0,39}-[0-9a-f]{12}\.png")


class CastError(SceneError):
    """Something about the cast cannot be done. Says what, and which member."""


# ---------------------------------------------------------------------------
# Reading and writing
# ---------------------------------------------------------------------------


def _editing(task_id: str):
    # The same per-task lock every scene edit takes: a member removed while a
    # scene's cast is being set must not be written back by the other.
    from app.services import scene_editor

    return scene_editor._editing(task_id)


def _words(value: Any, most: int) -> str:
    return " ".join(str(value or "").split())[:most].strip()


def _clean(raw: Any) -> Optional[dict]:
    if not isinstance(raw, dict):
        return None
    member_id = str(raw.get("id") or "").strip()
    name = _words(raw.get("name"), NAME_CHARS)
    if not _ID.fullmatch(member_id) or not name:
        return None
    kind = str(raw.get("kind") or "").strip()
    picture = str(raw.get("file") or "").strip()
    earlier = [
        str(one) for one in raw.get("earlier") or []
        if isinstance(one, str) and _FILE.fullmatch(one)
    ][:MOST_EARLIER]
    return {
        "id": member_id,
        "kind": kind if kind in KINDS else "character",
        "name": name,
        "description": _words(raw.get("description"), DESCRIPTION_CHARS),
        "file": picture if _FILE.fullmatch(picture) else "",
        # Only a picture can be approved.
        "approved": bool(raw.get("approved")) and _FILE.fullmatch(picture) is not None,
        "made": str(raw.get("made") or ""),
        "earlier": earlier,
    }


def members(task_id: str) -> list[dict]:
    """The cast, as stored. Empty when the video has none."""
    stored = task_artifacts.read_script_data(task_id).get(KEY)
    listed = stored.get("members") if isinstance(stored, dict) else None
    return [one for one in (_clean(raw) for raw in listed or []) if one]


def _save(task_id: str, listed: list[dict]) -> None:
    if not task_artifacts.patch_script_data(task_id, **{KEY: {"members": listed}}):
        raise CastError("the cast could not be saved")


def _find(listed: list[dict], member_id: Any) -> dict:
    wanted = str(member_id or "").strip()
    for one in listed:
        if one["id"] == wanted:
            return one
    raise CastError(f"there is no {wanted!r} in this video's cast")


def scene_cast(scene: Any) -> list[str]:
    """The ids of the members a scene shows, in order."""
    listed = scene.get(KEY) if isinstance(scene, dict) else None
    return [str(one) for one in listed or [] if isinstance(one, str)]


def _new_id(name: str, kind: str, taken: Iterable[str]) -> str:
    """An id for a new member, out of its name where it can be: ``maria``,
    ``the-farmhouse``. Readable in a scene plan and in a file name."""
    taken = set(taken)
    slug = re.sub(r"[^a-z0-9]+", "-", name.casefold()).strip("-")[:32].strip("-")
    if not slug or not slug[0].isalnum():
        slug = f"{kind[0]}{uuid.uuid4().hex[:6]}"
    candidate, number = slug, 2
    while candidate in taken:
        candidate = f"{slug}-{number}"
        number += 1
    return candidate


# ---------------------------------------------------------------------------
# What the editor shows
# ---------------------------------------------------------------------------


def picture_url(task_id: str, name: str, endpoint: str = "") -> str:
    if not name:
        return ""
    base = (endpoint or "").rstrip("/")
    return f"{base}/api/v1/tasks/{task_id}/cast/pictures/{name}"


def describe(task_id: str, endpoint: str = "", *, check: bool = True) -> dict:
    """The cast for the editor: each member with its picture, the pictures it
    had before, and the scenes it is in; and whether the scenes can be drawn.

    ``check`` also asks the image server whether it can draw with reference
    pictures. The timeline carries the cast without it: it is read after
    every edit, and a server that is down would hold each read for seconds."""
    listed = members(task_id)
    where: dict[str, list[int]] = {one["id"]: [] for one in listed}
    scenes = scene_manifest.load(task_id)["scenes"]
    for scene in scenes:
        for member_id in scene_cast(scene):
            if member_id in where:
                where[member_id].append(int(scene.get("index", 0)))
    shown = []
    for one in listed:
        shown.append({
            **{key: one[key] for key in ("id", "kind", "name", "description",
                                          "approved", "made", "file")},
            "picture": picture_url(task_id, one["file"], endpoint),
            "earlier": [
                {"file": name, "picture": picture_url(task_id, name, endpoint)}
                for name in one["earlier"]
            ],
            "scenes": where.get(one["id"], []),
        })
    waiting = [one["name"] for one in listed if not one["approved"]]
    described = {
        "members": shown,
        "kinds": list(KINDS),
        "most_per_scene": MOST_PER_SCENE,
        "most_members": MOST_MEMBERS,
        "approved": len(listed) - len(waiting),
        # The scenes can be drawn: nobody in the cast, or everybody approved.
        "ready": not waiting,
        "waiting": waiting,
        # Prompts that still describe a member in the cast's own words, which
        # "Name the cast in the prompts" turns into names.
        "pasted": pasted_in(task_id, scenes, listed),
        # What the last check of the scenes proposed (``check``).
        "proposals": proposals(task_id, scenes, listed),
    }
    if check:
        from app.services import scene_editor

        model = str(getattr(scene_editor.load_params(task_id), "image_model", "") or "")
        # Google's models draw with reference pictures themselves.
        described["available"] = (
            {"ok": True, "reason": "", "model": model}
            if material.is_google_model(model) and material.google_image_models()
            else availability()
        )
    return described


_AVAILABLE: dict = {"at": 0.0, "answer": None}
#: How long an answer about the image server is believed, in seconds.
_AVAILABLE_SECONDS = 15.0


def availability() -> dict:
    """Whether the image server can draw with reference pictures.

    Asked of its ``/health``, which names the model that does it for each of
    its own (``withReferences``). A server started before that existed has no
    such field and would draw a plain picture, ignoring the references; the
    drawing itself checks that too (``material``), but saying so here lets
    the editor say it before anything is drawn.
    """
    now = time.monotonic()
    if _AVAILABLE["answer"] is not None and now - _AVAILABLE["at"] < _AVAILABLE_SECONDS:
        return _AVAILABLE["answer"]
    answer = _ask_the_image_server()
    _AVAILABLE.update(at=now, answer=answer)
    return answer


def _ask_the_image_server() -> dict:
    import requests

    base = str(config.app.get("openai_image_base_url", "") or "").strip().rstrip("/")
    model = str(config.app.get("openai_image_model", "") or "").strip()
    if not base or not model:
        return {"ok": False, "reason": "the image server is not set up "
                "(openai_image_base_url and openai_image_model in config.toml)"}
    root = base[:-3] if base.endswith("/v1") else base
    try:
        response = requests.get(f"{root}/health", timeout=3)
        health = response.json() if response.status_code == 200 else None
    except Exception as exc:  # noqa: BLE001 - any failure is "cannot tell"
        return {"ok": None, "reason": f"the image server at {root} is not answering "
                f"({type(exc).__name__}); start it to draw the cast"}
    if not isinstance(health, dict):
        return {"ok": False, "reason": f"{root} does not look like the local image "
                "server, which is the one that draws with reference pictures"}
    drawers = health.get("withReferences")
    if not isinstance(drawers, dict):
        return {"ok": False, "reason": "the image server running was started before "
                "it could draw with reference pictures; stop it and start it again "
                "(scripts/start-local.sh)"}
    if model not in drawers:
        return {"ok": False, "reason": f"the image server has no model that draws "
                f"with reference pictures for {model!r}"}
    return {"ok": True, "reason": "", "model": drawers[model]}


# ---------------------------------------------------------------------------
# Changing the cast
# ---------------------------------------------------------------------------


def _require_idle(task_id: str) -> None:
    from app.services import scene_editor

    scene_editor._require_idle(task_id)


def _kind(value: Any) -> str:
    kind = str(value or "").strip().lower()
    if kind not in KINDS:
        raise CastError(f"a member of the cast is one of {', '.join(KINDS)}, not {kind!r}")
    return kind


def add(task_id: str, *, kind: Any, name: Any, description: Any = "") -> dict:
    """A new member, with no picture yet."""
    _require_idle(task_id)
    kind = _kind(kind)
    name = _words(name, NAME_CHARS)
    if not name:
        raise CastError("a member of the cast needs a name")
    with _editing(task_id):
        listed = members(task_id)
        if len(listed) >= MOST_MEMBERS:
            raise CastError(
                f"a cast has at most {MOST_MEMBERS} members; remove one first")
        if any(one["name"].casefold() == name.casefold() for one in listed):
            raise CastError(f"{name} is already in the cast")
        member = {
            "id": _new_id(name, kind, (one["id"] for one in listed)),
            "kind": kind, "name": name,
            "description": _words(description, DESCRIPTION_CHARS),
            "file": "", "approved": False, "made": "", "earlier": [],
        }
        listed.append(member)
        _save(task_id, listed)
    return member


def update(task_id: str, member_id: Any, *, kind: Any = None, name: Any = None,
           description: Any = None) -> dict:
    """A member's kind, name or description. The picture stays, and stays
    approved: it is what the scenes will be drawn with, whatever the words say.
    Drawing it again from the new description is the user's next click."""
    _require_idle(task_id)
    with _editing(task_id):
        listed = members(task_id)
        member = _find(listed, member_id)
        if kind is not None:
            member["kind"] = _kind(kind)
        if name is not None:
            name = _words(name, NAME_CHARS)
            if not name:
                raise CastError("a member of the cast needs a name")
            if any(one is not member and one["name"].casefold() == name.casefold()
                   for one in listed):
                raise CastError(f"{name} is already in the cast")
            member["name"] = name
        if description is not None:
            member["description"] = _words(description, DESCRIPTION_CHARS)
        _save(task_id, listed)
    return member


def remove(task_id: str, member_id: Any) -> dict:
    """Takes a member out of the cast and out of every scene. Its pictures
    stay on disk, like every picture this app has drawn."""
    from app.services import edit_history

    _require_idle(task_id)
    with _editing(task_id):
        listed = members(task_id)
        member = _find(listed, member_id)
        listed.remove(member)
        scenes = scene_manifest.load(task_id)["scenes"]
        touched = False
        for scene in scenes:
            ids = scene_cast(scene)
            if member["id"] in ids:
                kept = [one for one in ids if one != member["id"]]
                if kept:
                    scene[KEY] = kept
                else:
                    scene.pop(KEY, None)
                touched = True
        touched = _unname(scenes, [member]) or touched
        _save(task_id, listed)
        if touched:
            with edit_history.labelled(f"Remove {member['name']} from the cast"):
                scene_manifest.save_scenes(task_id, scenes)
    return member


def set_for_scene(task_id: str, index: Any, ids: Any) -> dict:
    """Which members a scene shows. The order is the order of the reference
    pictures the scene is drawn with."""
    from app.services import edit_history, scene_editor

    _require_idle(task_id)
    if not isinstance(ids, (list, tuple)):
        raise CastError("the cast of a scene is a list of member ids")
    with _editing(task_id):
        known = {one["id"]: one for one in members(task_id)}
        wanted: list[str] = []
        for one in ids:
            member_id = str(one or "").strip()
            if member_id not in known:
                raise CastError(f"there is no {member_id!r} in this video's cast")
            if member_id not in wanted:
                wanted.append(member_id)
        if len(wanted) > MOST_PER_SCENE:
            raise CastError(
                f"a scene can show at most {MOST_PER_SCENE} members of the cast: "
                "the picture is drawn with one reference picture for each")
        scenes = scene_editor._scenes_or_fail(task_id)
        position = scene_editor._scene_at(scenes, index)
        if wanted:
            scenes[position][KEY] = wanted
        else:
            scenes[position].pop(KEY, None)
        with edit_history.labelled(f"Cast of scene {position + 1}"):
            scene_manifest.save_scenes(task_id, scenes)
        return scene_manifest.load(task_id)["scenes"][position]


def approve(task_id: str, member_id: Any, approved: bool = True) -> dict:
    """Approves a member's picture, or takes the approval back."""
    with _editing(task_id):
        listed = members(task_id)
        member = _find(listed, member_id)
        if approved and not member["file"]:
            raise CastError(
                f"{member['name']} has no picture yet; draw or upload one first")
        member["approved"] = bool(approved)
        _save(task_id, listed)
    return member


def use_earlier(task_id: str, member_id: Any, name: Any) -> dict:
    """Goes back to a picture the member had before. Not approved: the user
    looks at it again and says so."""
    wanted = str(name or "").strip()
    with _editing(task_id):
        listed = members(task_id)
        member = _find(listed, member_id)
        if wanted not in member["earlier"]:
            raise CastError(f"{wanted!r} is not an earlier picture of {member['name']}")
        if not os.path.isfile(_path(task_id, wanted)):
            raise CastError("that picture is no longer on disk")
        member["earlier"].remove(wanted)
        _put_picture(member, wanted, made="earlier")
        _save(task_id, listed)
    return member


def _put_picture(member: dict, name: str, *, made: str) -> None:
    if member["file"] and member["file"] != name:
        member["earlier"] = ([member["file"]] + [
            one for one in member["earlier"] if one not in (member["file"], name)
        ])[:MOST_EARLIER]
    member["file"] = name
    member["made"] = made
    member["approved"] = False


# ---------------------------------------------------------------------------
# Pictures
# ---------------------------------------------------------------------------


def _folder(task_id: str) -> str:
    return os.path.join(utils.task_dir(str(task_id)), FOLDER)


def _path(task_id: str, name: str) -> str:
    return os.path.join(_folder(task_id), name)


def picture_path(task_id: str, name: Any) -> str:
    """Where one of the cast's pictures is. Only names this module made."""
    wanted = str(name or "").strip()
    if not _FILE.fullmatch(wanted):
        raise CastError("that is not the name of a picture of the cast")
    path = _path(task_id, wanted)
    if not os.path.isfile(path):
        raise CastError("that picture of the cast is not on disk")
    return path


def _keep(task_id: str, member_id: str, data: bytes) -> str:
    """Writes a PNG into the cast folder under its content's name."""
    name = f"{member_id}-{hashlib.sha256(data).hexdigest()[:12]}.png"
    path = _path(task_id, name)
    if not os.path.isfile(path):
        os.makedirs(_folder(task_id), exist_ok=True)
        with open(path + ".part", "wb") as handle:
            handle.write(data)
        os.replace(path + ".part", path)
    return name


def _png(raw: bytes) -> bytes:
    """Any picture as PNG bytes, decoded and checked the way uploads are."""
    from PIL import Image

    with Image.open(io.BytesIO(raw)) as opened:
        opened.load()
        picture = opened.convert("RGB")
    out = io.BytesIO()
    picture.save(out, format="PNG")
    return out.getvalue()


def keep_upload(task_id: str, member_id: Any, raw: bytes, filename: str = "") -> dict:
    """A picture of the user's own for a member: a photo of the actor, a
    drawing, a place they know. Checked and re-encoded like any upload."""
    try:
        picture = reference_image.uploaded(raw, filename or "that file")
    except reference_image.ReferenceImageError as exc:
        raise CastError(str(exc)) from exc
    with _editing(task_id):
        listed = members(task_id)
        member = _find(listed, member_id)
        _put_picture(member, _keep(task_id, member["id"], picture.data), made="uploaded")
        _save(task_id, listed)
    return member


def check_draw(task_id: str, member_id: Any, instruction: Any = "") -> dict:
    """What drawing a member's picture needs, checked when it is asked for
    rather than minutes later in the queue."""
    from app.services import scene_editor

    _require_idle(task_id)
    scene_editor._require_free_card()
    params = scene_editor.load_params(task_id)
    if str(getattr(params, "video_source", "") or "") != "openai_image":
        raise CastError(
            "the cast is drawn by the local image server, and this video's "
            "pictures come from somewhere else")
    member = _find(members(task_id), member_id)
    change = _words(instruction, INSTRUCTION_CHARS)
    if change and not member["file"]:
        raise CastError(
            f"there is no picture of {member['name']} to change yet; draw one first")
    if not change and not member["description"]:
        raise CastError(
            f"say what {member['name']} looks like first: the picture is drawn "
            "from that")
    return {**member, "instruction": change}


#: Words that put somebody into a place's picture. Qwen-Image-Edit draws what a
#: prompt names, said in any way: "reapers with sickles" in a barley field's
#: description, "benches where elders sit" at a gate, even "There're no people
#: in the image", drew them, and every scene drawn with the place then had
#: those tiny figures in it next to a full-size cast member.
_PEOPLE_WORDS = re.compile(
    r"\b(?:people|persons?|person's|man|men|woman|women|child|children|kids?|"
    r"boys?|girls?|babies|baby|crowds?|villagers?|workers?|reapers?|harvesters?|"
    r"farmers?|shepherds?|elders?|soldiers?|guards?|merchants?|traders?|"
    r"vendors?|sellers?|priests?|monks?|travell?ers?|pilgrims?|visitors?|"
    r"customers?|passers-by|passersby|pedestrians?|townspeople|townsfolk|"
    r"figures?|someone|somebody|anyone|anybody|nobody|no one|everyone|"
    r"families|family|servants?|slaves?|laborers?|labourers?|fishermen|"
    r"fisherman|sailors?|animals?|sheep|goats?|cattle|cows?|horses?|donkeys?|"
    r"camels?|dogs?|cats?|birds?|pessoas?|homens?|mulher(?:es)?|crian[çc]as?|"
    r"ningu[ée]m|gente)\b",
    re.IGNORECASE,
)
#: Where a clause turns from the place to who is in it: "benches along the
#: sides where elders sit" keeps its benches.
_TURNS = re.compile(r"\s+(?:where|with|and|full of|filled with|crowded with|"
                    r"busy with|in which|on which|while)\s+", re.IGNORECASE)


def place_look(description: str) -> str:
    """A place's description without the people and animals it names, which
    would be drawn into its picture (``_PEOPLE_WORDS``). A clause that names
    them keeps what comes before it turns to them, or goes."""
    kept = []
    for clause in re.split(r"(?<=[,;.])\s+", str(description or "").strip()):
        if not _PEOPLE_WORDS.search(clause):
            kept.append(clause)
            continue
        cut = clause
        while _PEOPLE_WORDS.search(cut):
            turns = list(_TURNS.finditer(cut))
            if not turns:
                cut = ""
                break
            cut = cut[:turns[-1].start()]
        if cut.strip(" ,;."):
            end = clause[-1] if clause[-1] in ",;." else ""
            kept.append(cut.rstrip(" ,;.") + end)
    return " ".join(kept).strip().rstrip(",;")


def sheet_prompt(member: dict) -> str:
    """What a member's own picture shows: one of them, whole, plainly lit, on
    nothing. The scenes are drawn with it, so anything else in it (a second
    person, a busy background) would be carried into every scene."""
    look = member["description"]
    # The background is asked for without naming what should not be on it:
    # "no ground, water or scenery" drew clay waves at Maria's feet.
    if member["kind"] == "character":
        return (f"{look}. A full-length character reference of this one person "
                "alone, the whole figure from head to feet, standing, facing the "
                "viewer, a calm expression, on a plain, empty light grey backdrop "
                "with nothing else in the picture, even soft light")
    if member["kind"] == "place":
        # Said without naming anyone ("nobody in it" names somebody), from a
        # description without the people it named (``place_look``).
        look = place_look(look) or member["name"]
        return (f"{member['name']}: {look}. An establishing view of this place, "
                "the whole of it in view, deserted and quiet, even daylight")
    return (f"{member['name']}: {look}. This one object alone, the whole of it, "
            "in the middle of a plain light grey background, with nothing else "
            "in the picture, even soft light")


_KEEPS = {
    "character": "the same face, hair, body and clothes",
    "place": "the same place, with the same buildings, layout, materials and colours",
    "thing": "the same object, with the same shape, colours and materials",
}


def change_prompt(member: dict, instruction: str) -> str:
    """The instruction for changing a member's picture, drawn from that picture."""
    return (f"Change Picture 1: {instruction.rstrip('.')}. Keep everything else "
            f"exactly as it is: {_KEEPS[member['kind']]}, the same style, light, "
            "framing and background.")


def _size_of(data: bytes) -> str:
    from PIL import Image

    with Image.open(io.BytesIO(data)) as opened:
        return f"{opened.width}x{opened.height}"


def draw(task_id: str, member_id: Any, instruction: Any = "") -> dict:
    """Draws a member's picture, or changes the one it has. Slow (a minute or
    more): the queue runs it. The new picture is not approved."""
    from app.services import scene_editor

    asked = check_draw(task_id, member_id, instruction)
    params = scene_editor.load_params(task_id)
    template = scene_editor._image_prompt_template(params, None)
    try:
        # The video's model draws a new picture (a change is drawn from the
        # picture, which the image server gives the reference model).
        with material.drawing_with(getattr(params, "image_model", "")):
            endpoint, model = material._openai_image_endpoint()
    except ValueError as exc:
        raise CastError(str(exc).strip("\n #")) from exc
    if asked["instruction"]:
        with open(picture_path(task_id, asked["file"]), "rb") as handle:
            current = handle.read()
        payload = {
            "model": model, "n": 1, "size": _size_of(current),
            "prompt": change_prompt(asked, asked["instruction"]),
            "references": [base64.b64encode(current).decode("ascii")],
        }
    else:
        # A person or an object stands alone on a plain backdrop: a style's
        # sentences about the water or the sky its description happens to
        # mention ("a sailor's cap") would draw them around it. A place is the
        # world of its scenes, and gets them (``ImageStyle.if_shown``).
        payload = {
            "model": model, "n": 1, "size": SIZES[asked["kind"]],
            "prompt": material._openai_image_prompt(
                sheet_prompt(asked), template, alone=asked["kind"] != "place",
                nobody=asked["kind"] != "character"),
        }
    logger.info(
        f"drawing {asked['name']} ({asked['kind']}) for the cast of {task_id}"
        + (f", changed: {asked['instruction']!r}" if asked["instruction"] else "")
    )
    try:
        raw, failure = material._request_openai_image(endpoint, payload)
    except Exception as exc:  # noqa: BLE001 - the queue shows the reason
        raise CastError(f"the picture of {asked['name']} was not drawn: {exc}") from exc
    if raw is None:
        raise CastError(f"the picture of {asked['name']} was not drawn: {failure}")
    try:
        data = _png(raw)
    except Exception as exc:  # noqa: BLE001
        raise CastError(
            f"the image server's answer for {asked['name']} is not a picture: {exc}"
        ) from exc
    with _editing(task_id):
        listed = members(task_id)
        # Found again: it may have been renamed, or removed, in the meantime.
        member = _find(listed, asked["id"])
        _put_picture(member, _keep(task_id, member["id"], data),
                     made="changed" if asked["instruction"] else "drawn")
        _save(task_id, listed)
    return member


# ---------------------------------------------------------------------------
# Drawing the scenes
# ---------------------------------------------------------------------------


def not_approved(task_id: str) -> list[dict]:
    return [one for one in members(task_id) if not one["approved"]]


def _names(listed: list[dict]) -> str:
    names = [one["name"] for one in listed]
    return names[0] if len(names) == 1 else ", ".join(names[:-1]) + " and " + names[-1]


def require_approved(task_id: str) -> None:
    """Refuses to draw the scenes while anyone in the cast is not approved."""
    waiting = not_approved(task_id)
    if waiting:
        raise CastError(
            f"approve the cast before the pictures are drawn: {_names(waiting)} "
            f"{'is' if len(waiting) == 1 else 'are'} not approved yet "
            "(the Cast panel)")


def _shown_in(task_id: str, scene: dict) -> list[dict]:
    ids = scene_cast(scene)
    if not ids:
        return []
    known = {one["id"]: one for one in members(task_id)}
    shown = [known[one] for one in ids if one in known]
    waiting = [one for one in shown if not one["approved"] or not one["file"]]
    if waiting:
        raise CastError(
            f"this scene shows {_names(waiting)}, who "
            f"{'is' if len(waiting) == 1 else 'are'} not approved in the cast yet")
    return shown


def require_ready_for(task_id: str, scene: dict) -> None:
    """Refuses to draw a scene whose members are not all approved."""
    _shown_in(task_id, scene)


def references_for(task_id: str, scene: dict) -> list[dict]:
    """``[{"id", "name", "kind", "description", "b64"}]``: the pictures a
    scene is drawn with, in the scene's order. Empty for a scene that shows
    nobody in the cast."""
    found = []
    for member in _shown_in(task_id, scene):
        try:
            with open(picture_path(task_id, member["file"]), "rb") as handle:
                data = handle.read()
        except (OSError, CastError) as exc:
            raise CastError(
                f"the picture of {member['name']} could not be read: {exc}") from exc
        found.append({"id": member["id"], "name": member["name"],
                      "kind": member["kind"],
                      "description": member["description"],
                      "b64": base64.b64encode(data).decode("ascii")})
    return found


# ---------------------------------------------------------------------------
# Named in the prompts
# ---------------------------------------------------------------------------
#
# A scene's prompt names a member (``@maria unlocking the door of @shop at
# dawn``) and does not describe her: what she looks like is written once, in
# the cast. The words the image model is sent are made when the picture is
# drawn (``drawn_from``): a member whose picture goes with the request is
# called by name, which is what the request calls the picture; a member whose
# picture does not go (a fourth one, a scene drawn from a photo, a model that
# takes no pictures) is described in the cast's words. So a description
# changed in the cast is changed in every scene, and a prompt says what
# happens in its picture rather than a hundred words of hair and tunics.
#
# A prompt that names nobody is sent as it is written, as it always was.


#: ``@maria``. Not the ``@`` of an address ("a@b").
_MENTION = re.compile(r"(?<![\w@])@([a-z0-9][a-z0-9-]{0,39})", re.IGNORECASE)
#: The shortest description worth finding in a prompt: "a ship" would be
#: found in prompts that are about some other ship.
_PASTED_CHARS = 24


def _each_mention(text: str, known: Any):
    """``(start, end, id)`` for each mention of a member in ``known``.
    ``@maria-`` and ``@shop-window`` name ``maria`` and ``shop`` when that is
    who the cast has; an ``@word`` that names nobody is left alone."""
    for found in _MENTION.finditer(text):
        word = found.group(1).lower()
        while word and word not in known:
            cut = word.rfind("-")
            word = word[:cut] if cut > 0 else ""
        if word:
            yield found.start(), found.start() + 1 + len(word), word


def named_in(text: Any, known: Any) -> list[str]:
    """The ids of the members a prompt names, in order, each once."""
    found: list[str] = []
    for _start, _end, member_id in _each_mention(str(text or ""), known):
        if member_id not in found:
            found.append(member_id)
    return found


def written_out(text: Any, listed: list[dict], pictured: Iterable[str] = ()) -> str:
    """A prompt with its mentions written out for whoever reads it next: the
    name of a member in ``pictured`` (its picture is shown with the words),
    the description of every other."""
    text = str(text or "")
    if "@" not in text:
        return text
    known = {one["id"]: one for one in listed}
    shown = set(pictured)
    parts: list[str] = []
    at = 0
    for start, end, member_id in _each_mention(text, known):
        member = known[member_id]
        words = member["name"] if member_id in shown else (
            member["description"] or member["name"])
        words = words.strip().rstrip(".").strip()
        parts.append(text[at:start])
        if member_id not in shown and not "".join(parts).strip():
            # A description that opens the prompt opens it as a sentence.
            words = words[:1].upper() + words[1:]
        parts.append(words)
        at = end
    parts.append(text[at:])
    return "".join(parts)


def drawn_from(task_id: str, term: Any, pictured: Iterable[str] = ()) -> str:
    """What a scene's picture is drawn from: its prompt, with the members it
    names written out. ``pictured`` are the ids whose pictures go with it."""
    term = str(term or "")
    if "@" not in term:
        return term
    return written_out(term, members(task_id), pictured)


def in_words(task_id: str, text: Any) -> str:
    """A prompt for a reader that is shown no pictures: every member it names
    in the cast's words."""
    return drawn_from(task_id, text, ())


def follow_prompt(task_id: str, scene: dict, before: Any, after: Any) -> None:
    """A member newly named in a scene's prompt is in its picture: added to
    the scene while there is room for its picture. Only the newly named: one
    taken off the scene by hand stays off, and is then drawn from its
    description. Called with the task's lock held, before the scene is saved.
    """
    after = str(after or "")
    if "@" not in after:
        return
    known = {one["id"] for one in members(task_id)}
    already = set(named_in(before, known))
    ids = scene_cast(scene)
    for member_id in named_in(after, known):
        if member_id in already or member_id in ids:
            continue
        if len(ids) >= MOST_PER_SCENE:
            break
        ids.append(member_id)
    if ids:
        scene[KEY] = ids


def relinked(text: Any, listed: list[dict], ids: Iterable[str]) -> str:
    """Names back into mentions, for the members in ``ids``: a prompt the
    language model rewrote was shown with names (``written_out``) and comes
    back with them."""
    text = str(text or "")
    wanted = set(ids)
    # Longest names first: "Noé" must not be taken out of "Mulher de Noé".
    for member in sorted(listed, key=lambda one: -len(one["name"])):
        if member["id"] not in wanted:
            continue
        text = re.sub(
            r"(?<![\w@])" + re.escape(member["name"]) + r"(?!\w)",
            lambda _found, member_id=member["id"]: f"@{member_id}",
            text, flags=re.IGNORECASE)
    return text


def _unname(scenes: list[dict], gone: list[dict]) -> bool:
    """Members leaving the cast: where a prompt names one, their description
    is written in its place, so the prompt still says who is in the picture.
    Whether any prompt changed."""
    if not gone:
        return False
    changed = False
    for scene in scenes:
        prompt = str(scene.get("keyword") or "")
        if "@" not in prompt:
            continue
        written = written_out(prompt, gone)
        if written != prompt:
            scene["keyword"] = written
            changed = True
    return changed


def _pasted(member: dict, looks: dict) -> list[str]:
    """The words a prompt may have described a member with: its description,
    and the look the scene plan gave it, which the plan's prompts repeat."""
    found = []
    for words in (member["description"], looks.get(member["id"], "")):
        words = " ".join(str(words or "").split()).rstrip(".").strip()
        if len(words) >= _PASTED_CHARS and words not in found:
            found.append(words)
    return found


def _plan_looks(task_id: str) -> dict:
    from app.services import scene_editor

    try:
        planned = getattr(scene_editor.load_params(task_id), "cast_plan", None)
    except SceneError:
        planned = None
    return {
        str(one.get("id") or ""): str(one.get("look") or "")
        for one in planned or [] if isinstance(one, dict)
    }


def _named_for_pasted(prompt: str, listed: list[dict], looks: dict) -> str:
    """A prompt with each member's description, where it is written out,
    replaced by the member's name (``@id``)."""
    phrases = [(words, member["id"]) for member in listed
               for words in _pasted(member, looks)]
    # Longest first: one description may begin with another.
    for words, member_id in sorted(phrases, key=lambda one: -len(one[0])):
        prompt = re.sub(
            re.escape(words) + r"(?!\w)",
            lambda _found, member_id=member_id: f"@{member_id}",
            prompt, flags=re.IGNORECASE)
    return prompt


def pasted_in(task_id: str, scenes: list[dict], listed: list[dict]) -> int:
    """How many prompts still describe a member in the cast's own words."""
    if not listed:
        return 0
    looks = _plan_looks(task_id)
    count = 0
    for scene in scenes:
        prompt = str(scene.get("keyword") or "")
        if prompt and _named_for_pasted(prompt, listed, looks) != prompt:
            count += 1
    return count


def name_in_prompts(task_id: str) -> dict:
    """Every prompt that describes a member in the cast's words names it
    instead. Nothing else about a scene changes: who is in its picture stays
    as it is. One step back in the history undoes it."""
    from app.services import edit_history

    _require_idle(task_id)
    with _editing(task_id):
        listed = members(task_id)
        if not listed:
            raise CastError("this video has no cast yet")
        looks = _plan_looks(task_id)
        scenes = scene_manifest.load(task_id)["scenes"]
        changed = 0
        for scene in scenes:
            prompt = str(scene.get("keyword") or "")
            named = _named_for_pasted(prompt, listed, looks) if prompt else prompt
            if named != prompt:
                scene["keyword"] = named
                changed += 1
        if changed:
            with edit_history.labelled("Name the cast in the prompts"):
                scene_manifest.save_scenes(task_id, scenes)
    logger.info(f"the cast of {task_id} is named in {changed} prompts")
    return {"scenes": changed}


# ---------------------------------------------------------------------------
# Checking the scenes against the cast
# ---------------------------------------------------------------------------
#
# Who is in a scene's picture was said once, by whoever wrote the scene plan
# or by the language model, and a prompt can show "the huge wooden ship in the
# distance" without the ark's picture going with it. The check reads every
# prompt against the cast and proposes: this scene shows that member, and
# these are the words that stand for it. Nothing changes until the user
# accepts a proposal; accepting names the member in the prompt and puts it in
# the picture.

#: In ``script.json``, next to the cast.
CHECK_KEY = "cast_check"
#: The most words that stand for one member. More is a sentence, and putting
#: a name in its place would take what happens out of the prompt.
_QUOTE_WORDS = 14
_ARTICLE = re.compile(r"\b(?:a|an|the)\s+$", re.IGNORECASE)


def proposals(task_id: str, scenes: Optional[list[dict]] = None,
              listed: Optional[list[dict]] = None) -> list[dict]:
    """What the last check proposed and is still true: the scene is there, the
    member is in the cast, the words are still in the prompt."""
    stored = task_artifacts.read_script_data(task_id).get(CHECK_KEY)
    kept = stored.get("proposals") if isinstance(stored, dict) else None
    if not kept:
        return []
    if scenes is None:
        scenes = scene_manifest.load(task_id)["scenes"]
    if listed is None:
        listed = members(task_id)
    known = {one["id"]: one for one in listed}
    where = {scene_manifest.scene_id(scene): scene for scene in scenes}
    found = []
    for one in kept:
        if not isinstance(one, dict):
            continue
        scene = where.get(str(one.get("scene") or ""))
        member = known.get(str(one.get("member") or ""))
        if scene is None or member is None:
            continue
        prompt = str(scene.get("keyword") or "")
        quote = str(one.get("quote") or "")
        ids = scene_cast(scene)
        if member["id"] in named_in(prompt, known):
            continue
        if quote and quote.casefold() not in prompt.casefold():
            quote = ""
        if not quote and member["id"] in ids:
            continue
        found.append({
            "scene": scene_manifest.scene_id(scene),
            "index": int(scene.get("index", 0)),
            "member": member["id"],
            "name": member["name"],
            "quote": quote,
            "prompt": prompt,
            # Whether its picture goes with the scene's once accepted.
            "pictured": member["id"] in ids or len(ids) < MOST_PER_SCENE,
        })
    return found


def check(task_id: str, *, app_config=None) -> dict:
    """Asks the language model which members each scene's picture shows that
    its prompt does not name, and keeps the answer as proposals. Changes no
    scene."""
    from app.services import scene_editor

    listed = members(task_id)
    if not listed:
        raise CastError("this video has no cast yet")
    params = scene_editor.load_params(task_id)
    manifest = scene_manifest.load(task_id)
    scenes = manifest["scenes"]
    if not scenes:
        raise CastError("this video has no scenes yet")
    spoken = scene_editor.narration_for_scenes(task_id, manifest)
    known = {one["id"]: one for one in listed}
    keys = {one["id"]: f"M{number}" for number, one in enumerate(listed, start=1)}
    back = {key: member_id for member_id, key in keys.items()}

    # The model reads names where the prompt names somebody, and is asked
    # for whoever is shown under other words.
    asked = [
        (spoken[at] if at < len(spoken) else "",
         written_out(str(scene.get("keyword") or "").strip(), listed, known))
        for at, scene in enumerate(scenes)
    ]
    cast_list = [
        {"key": keys[one["id"]], "kind": one["kind"], "name": one["name"],
         "look": one["description"]}
        for one in listed
    ]
    subject = str(getattr(params, "video_subject", "") or "")
    try:
        answer = llm.check_cast(subject, cast_list, asked, app_config=app_config)
    except llm.TermGenerationError as exc:
        raise CastError(f"the scenes could not be checked: {exc}") from exc

    kept = []
    for at, found in enumerate(answer):
        scene = scenes[at]
        prompt = str(scene.get("keyword") or "")
        if not prompt.strip():
            continue
        named = named_in(prompt, known)
        ids = scene_cast(scene)
        seen = set()
        for key, quote in found:
            member_id = back.get(key)
            if not member_id or member_id in named or member_id in seen:
                continue
            quote = _quoted(prompt, quote)
            # Its word alone is not believed: the model has to point at the
            # words of the prompt that show the member, and they cannot be
            # words that name another one.
            if not quote or any(
                    one["name"].casefold() in quote.casefold() for one in listed):
                continue
            seen.add(member_id)
            kept.append({"scene": scene_manifest.scene_id(scene),
                         "member": member_id, "quote": quote})
    with _editing(task_id):
        if not task_artifacts.patch_script_data(
                task_id, **{CHECK_KEY: {"proposals": kept, "at": time.time()}}):
            raise CastError("what the check found could not be saved")
    logger.info(f"checked the scenes of {task_id} against its cast: "
                f"{len(kept)} proposals")
    return {"proposals": proposals(task_id)}


def _quoted(prompt: str, quote: Any) -> str:
    """The model's quote as the prompt has it, or nothing: it has to be words
    of the prompt, and not ones that already name somebody."""
    quote = " ".join(str(quote or "").split()).strip(" \"'“”.,;:")
    if len(quote) < 3 or "@" in quote or len(quote.split()) > _QUOTE_WORDS:
        return ""
    at = prompt.casefold().find(quote.casefold())
    if at < 0 or len(prompt.casefold()) != len(prompt):
        return ""
    end = at + len(quote)
    # Whole words, and their article with them: "a distant @ark" reads, "a
    # @ark" in place of "a huge wooden ship" does not need its "a" either.
    if (at and prompt[at - 1].isalnum()) or (end < len(prompt) and prompt[end].isalnum()):
        return ""
    article = _ARTICLE.search(prompt[:at])
    if article:
        at = article.start()
    return prompt[at:end]


def _same(one: dict, pick: Any) -> bool:
    return (isinstance(pick, dict)
            and str(pick.get("scene") or "") == one["scene"]
            and str(pick.get("member") or "") == one["member"])


def _drop_proposals(task_id: str, picks: Optional[list]) -> None:
    stored = task_artifacts.read_script_data(task_id).get(CHECK_KEY)
    kept = stored.get("proposals") if isinstance(stored, dict) else None
    left = [] if picks is None else [
        one for one in kept or []
        if isinstance(one, dict) and not any(
            _same({"scene": str(one.get("scene") or ""),
                   "member": str(one.get("member") or "")}, pick)
            for pick in picks)
    ]
    task_artifacts.patch_script_data(
        task_id, **{CHECK_KEY: {**(stored if isinstance(stored, dict) else {}),
                                "proposals": left}})


def accept(task_id: str, picks: Any = None) -> dict:
    """Does what the check proposed, for ``picks`` (``[{"scene", "member"}]``)
    or for everything: the member is named in the prompt in place of the
    words that stood for it, and is in the scene's picture while there is
    room for it."""
    from app.services import edit_history

    _require_idle(task_id)
    if picks is not None and not isinstance(picks, (list, tuple)):
        raise CastError("what to accept is a list of {scene, member}")
    with _editing(task_id):
        scenes = scene_manifest.load(task_id)["scenes"]
        listed = members(task_id)
        wanted = [
            one for one in proposals(task_id, scenes, listed)
            if picks is None or any(_same(one, pick) for pick in picks)
        ]
        where = {scene_manifest.scene_id(scene): scene for scene in scenes}
        for one in wanted:
            scene = where[one["scene"]]
            prompt = str(scene.get("keyword") or "")
            if one["quote"]:
                at = prompt.casefold().find(one["quote"].casefold())
                if at >= 0:
                    scene["keyword"] = (
                        prompt[:at] + f"@{one['member']}"
                        + prompt[at + len(one["quote"]):])
            ids = scene_cast(scene)
            if one["member"] not in ids and len(ids) < MOST_PER_SCENE:
                scene[KEY] = ids + [one["member"]]
        if wanted:
            label = (f"Add {wanted[0]['name']} to scene {wanted[0]['index'] + 1}"
                     if len(wanted) == 1
                     else f"Add the cast to {len({one['scene'] for one in wanted})} scenes")
            with edit_history.labelled(label):
                scene_manifest.save_scenes(task_id, scenes)
        _drop_proposals(task_id, None if picks is None else list(picks))
    return {"accepted": len(wanted), "proposals": proposals(task_id)}


def dismiss(task_id: str, picks: Any = None) -> dict:
    """Forgets proposals without doing them: ``picks``, or all of them."""
    if picks is not None and not isinstance(picks, (list, tuple)):
        raise CastError("what to dismiss is a list of {scene, member}")
    with _editing(task_id):
        _drop_proposals(task_id, None if picks is None else list(picks))
    return {"proposals": proposals(task_id)}


# ---------------------------------------------------------------------------
# Finding the cast
# ---------------------------------------------------------------------------


def _replace(task_id: str, found: list[dict], per_scene: list[list[str]],
             *, automatic: bool) -> int:
    """Puts a whole new cast in, and says which scenes show which."""
    from app.services import edit_history

    with _editing(task_id):
        scenes = scene_manifest.load(task_id)["scenes"]
        staying = {one["id"] for one in found}
        _unname(scenes, [one for one in members(task_id) if one["id"] not in staying])
        for at, scene in enumerate(scenes):
            ids = per_scene[at] if at < len(per_scene) else []
            if ids:
                scene[KEY] = ids[:MOST_PER_SCENE]
            else:
                scene.pop(KEY, None)
        _save(task_id, found)
        if scenes:
            if automatic:
                with edit_history.automatic():
                    scene_manifest.save_scenes(task_id, scenes)
            else:
                with edit_history.labelled("Find the cast"):
                    scene_manifest.save_scenes(task_id, scenes)
    return len(found)


def find(task_id: str, *, automatic: bool = False, app_config=None) -> dict:
    """Asks the language model who and what comes back in the pictures, and
    makes that the cast. Replaces the cast there was (its pictures stay on
    disk). Members only one scene shows are left out: nothing has to match
    them. Returns what ``describe`` would, without asking the image server.
    """
    from app.services import scene_editor

    if not automatic:
        _require_idle(task_id)
    params = scene_editor.load_params(task_id)
    manifest = scene_manifest.load(task_id)
    scenes = manifest["scenes"]
    if not scenes:
        raise CastError("this video has no scenes yet")
    spoken = scene_editor.narration_for_scenes(task_id, manifest)
    # The cast there is is about to be replaced: where a prompt names one of
    # it, the model reads the description instead.
    before = members(task_id)
    pairs = [
        (spoken[at] if at < len(spoken) else "",
         written_out(str(scene.get("keyword") or "").strip(), before))
        for at, scene in enumerate(scenes)
    ]
    subject = str(getattr(params, "video_subject", "") or "")
    try:
        answer = llm.find_cast(subject, pairs, app_config=app_config)
    except llm.TermGenerationError as exc:
        raise CastError(f"the cast could not be found: {exc}") from exc
    found_scenes = answer["scenes"]
    counted: dict[str, int] = {}
    for ids in found_scenes:
        for key in ids:
            counted[key] = counted.get(key, 0) + 1
    # People first, then the most seen. Somebody in two scenes is worth a
    # picture; somebody in one has nothing to match.
    order = sorted(
        (key for key, times in counted.items() if times >= 2),
        key=lambda key: (answer["members"][key]["kind"] != "character", -counted[key]),
    )[:MOST_MEMBERS]
    ids: dict[str, str] = {}
    cast_list: list[dict] = []
    for key in order:
        one = answer["members"][key]
        member_id = _new_id(one["name"], one["kind"], ids.values())
        ids[key] = member_id
        cast_list.append({
            "id": member_id, "kind": one["kind"],
            "name": _words(one["name"], NAME_CHARS),
            "description": _words(one["look"], DESCRIPTION_CHARS),
            "file": "", "approved": False, "made": "", "earlier": [],
        })
    per_scene = [[ids[key] for key in listed if key in ids] for listed in found_scenes]
    _replace(task_id, cast_list, per_scene, automatic=automatic)
    logger.info(
        f"the cast of {task_id}: "
        + (", ".join(f"{one['name']} ({one['kind']}, {counted[key]} scenes)"
                     for key, one in zip(order, cast_list)) or "nobody comes back")
    )
    return {"members": cast_list,
            "scenes": sum(1 for listed in per_scene if listed)}


def keep_planned(task_id: str, plan_cast: Any, planned: Any) -> int:
    """The cast a scene plan named, and which of its scenes show whom. The
    plan was checked when it was read (``scene_plan.parse``)."""
    cast_list = [
        {"id": one["id"], "kind": one["kind"], "name": one["name"],
         "description": one["look"], "file": "", "approved": False, "made": "",
         "earlier": []}
        for one in plan_cast or []
    ]
    known = {one["id"] for one in cast_list}
    per_scene = [
        [one for one in (scene.get("cast") or []) if one in known]
        if isinstance(scene, dict) else []
        for scene in planned or []
    ]
    return _replace(task_id, cast_list, per_scene, automatic=True)


def after_scenes(task_id: str, params: Any) -> None:
    """When the scenes are first cut: the plan's cast, or one the language
    model finds when the video asked for it. Never stops the video: the
    editor's "Find the cast" does the same later."""
    plan_cast = getattr(params, "cast_plan", None)
    try:
        if plan_cast:
            count = keep_planned(task_id, plan_cast, getattr(params, "scene_plan", None))
            logger.info(f"the scene plan names a cast of {count} for {task_id}")
            # Whoever wrote the plan said which scenes show whom, once. The
            # scenes are read against the cast now, so that "the huge wooden
            # ship" in a scene drawn without the ship's picture is proposed
            # to the user before anything is drawn.
            try:
                found = check(task_id)["proposals"]
                logger.info(f"{len(found)} scenes of {task_id} may show the cast "
                            "without naming it; see the Cast window")
            except Exception as exc:  # noqa: BLE001 - the cast itself is kept
                logger.warning(f"could not check the scenes of {task_id} against "
                               f"its cast; the Cast window does the same: {exc}")
        elif getattr(params, "consistent_cast", False):
            found = find(task_id, automatic=True)
            logger.info(
                f"found a cast of {len(found['members'])} for {task_id}, in "
                f"{found['scenes']} scenes")
    except Exception as exc:  # noqa: BLE001 - see above
        logger.warning(
            f"could not set up the cast of {task_id}; it can be found from the "
            f"editor: {exc}")
