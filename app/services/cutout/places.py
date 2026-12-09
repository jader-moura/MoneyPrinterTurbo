"""Backgrounds of a cutout video: its cast's places, in layers for parallax.

A place of the cast (``cast``, kind ``place``) is drawn once and approved like
any member; in a cutout video it is drawn 16:9, without people and without
the style's eyes (``ImageStyle.of_people``). That picture is the **far**
layer: behind the characters, a little blurred.

The **near** layer is optional: a few plants, rocks or a fence along the
bottom of the frame, drawn on a plain backdrop in the same style and cut out
(``parts.silhouette``). In front of the characters, more blurred and moving
faster than the far layer when the camera moves, it gives the depth of a
puppet stage. It is drawn on its own rather than cut from the far picture,
which would leave a copy of the same bush behind it.

``test_still``: Blender renders the place with a rigged person of the cast in
front, so the scale, the layers and the blur can be checked.

Where it lives: ``<task>/cutout/places/<member>/`` (far.png, near.png,
test.png, place.json).
"""

from __future__ import annotations

import io
import json
import os
import shutil
import subprocess
import tempfile
from typing import Any, Optional

import numpy as np
from loguru import logger
from PIL import Image

from app.services import cast, material, scene_editor
from app.services.cutout import blender, parts, rig
from app.services.scene_manifest import SceneError
from app.utils import utils

FOLDER = os.path.join("cutout", "places")
#: Depth and blur of each layer in the renderer's units (see render_scene.py).
FAR = {"depth": 8, "blur": 4}
NEAR = {"depth": -3, "blur": 5, "overscan": 1.3}

NEAR_PROMPT = (
    "A low row of {what} along the bottom edge of the picture, seen from close"
    " by, filling only the lowest quarter of the frame; above them nothing but a"
    " plain solid light grey background. No people, no animals, no sky, no"
    " ground line."
)


class PlaceError(SceneError):
    pass


def folder(task_id: str, member_id: str) -> str:
    return os.path.join(utils.task_dir(str(task_id)), FOLDER, str(member_id))


def _member(task_id: str, member_id: Any) -> dict:
    member = cast._find(cast.members(task_id), member_id)
    if member["kind"] != "place":
        raise PlaceError(f"{member['name']} is not a place")
    if not member["file"] or not member["approved"]:
        raise PlaceError(f"approve a picture of {member['name']} first")
    return member


def _state(task_id: str, member_id: str) -> dict:
    try:
        with open(os.path.join(folder(task_id, member_id), "place.json"), encoding="utf-8") as handle:
            found = json.load(handle)
        return found if isinstance(found, dict) else {}
    except (OSError, ValueError):
        return {}


def _save_state(task_id: str, member_id: str, state: dict) -> None:
    os.makedirs(folder(task_id, member_id), exist_ok=True)
    with open(os.path.join(folder(task_id, member_id), "place.json"), "w", encoding="utf-8") as handle:
        json.dump(state, handle, indent=2)


def _far(task_id: str, member: dict) -> str:
    """The far layer: the approved picture, copied in as far.png (re-copied
    when the member is drawn again)."""
    out = folder(task_id, member["id"])
    os.makedirs(out, exist_ok=True)
    target = os.path.join(out, "far.png")
    state = _state(task_id, member["id"])
    if state.get("source") != member["file"] or not os.path.isfile(target):
        shutil.copyfile(cast.picture_path(task_id, member["file"]), target)
        for stale in ("near.png", "test.png"):
            if os.path.isfile(os.path.join(out, stale)):
                os.remove(os.path.join(out, stale))
        state = {"source": member["file"]}
        _save_state(task_id, member["id"], state)
    return target


def layers(task_id: str, member_id: Any) -> list[dict]:
    """The place's background entries for a scene JSON (absolute paths)."""
    member = _member(task_id, member_id)
    found = [{"image": _far(task_id, member), **FAR}]
    near = os.path.join(folder(task_id, member["id"]), "near.png")
    if os.path.isfile(near):
        found.append({"image": near, **NEAR})
    return found


def _near_subject(member: dict) -> str:
    """What grows or stands at the front of this place, said plainly."""
    look = f"{member['name']} {member['description']}".lower()
    if any(word in look for word in ("temple", "sanctuary", "house", "room", "interior",
                                     "palace", "hall", "tent", "chamber")):
        return "clay jars, a low wooden bench and a folded cloth"
    if any(word in look for word in ("sea", "shore", "beach", "lake", "river")):
        return "smooth rocks and tufts of beach grass"
    if any(word in look for word in ("city", "street", "village", "town", "market")):
        return "baskets, clay pots and a low stone wall"
    return "leafy bushes, tufts of grass and a few round rocks"


def draw_near(task_id: str, member_id: Any) -> str:
    """Draws the near layer and cuts it out. Slow: the queue runs it."""
    member = _member(task_id, member_id)
    _far(task_id, member)
    params = scene_editor.load_params(task_id)
    template = scene_editor._image_prompt_template(params, None)
    try:
        with material.drawing_with(getattr(params, "image_model", "")):
            endpoint, model = material._openai_image_endpoint()
    except ValueError as exc:
        raise PlaceError(str(exc).strip("\n #")) from exc
    prompt = material._openai_image_prompt(
        NEAR_PROMPT.format(what=_near_subject(member)), template, alone=True, nobody=True)
    raw, failure = material._request_openai_image(
        endpoint, {"model": model, "n": 1, "size": "1536x864", "prompt": prompt})
    if raw is None:
        raise PlaceError(f"the foreground of {member['name']} was not drawn: {failure}")
    picture = Image.open(io.BytesIO(raw)).convert("RGB")
    mask = parts.silhouette(picture)
    # Only what stands at the bottom: anything the model put higher up (a
    # cloud, a bird) would hang in front of the characters' faces.
    h = mask.shape[0]
    mask[: int(0.55 * h)] = False
    if mask.mean() < 0.01:
        raise PlaceError(f"the foreground of {member['name']} came back empty; draw it again")
    out = folder(task_id, member["id"])
    _to_corners(parts.layer(picture, mask, feather=1.0)).save(os.path.join(out, "near.png"))
    state = _state(task_id, member["id"])
    state["near"] = {"what": _near_subject(member), "share": round(float(mask.mean()), 3)}
    _save_state(task_id, member["id"], state)
    logger.info(f"the foreground of {member['name']} is drawn ({task_id})")
    return f"foreground drawn ({mask.mean():.0%} of the frame)"


#: How big the foreground's props are, against the picture they were drawn in.
CORNER_SCALE = 0.55


def _to_corners(layer: Image.Image) -> Image.Image:
    """The foreground's props, smaller, in the two bottom corners: the middle,
    where the people stand, stays clear. Its left half goes to the left
    corner, its right half to the right one."""
    width, height = layer.size
    small = layer.resize((int(width * CORNER_SCALE), int(height * CORNER_SCALE)), Image.LANCZOS)
    half = small.width // 2
    out = Image.new("RGBA", layer.size, (0, 0, 0, 0))
    out.alpha_composite(small.crop((0, 0, half, small.height)), (0, height - small.height))
    out.alpha_composite(small.crop((half, 0, small.width, small.height)),
                        (width - (small.width - half), height - small.height))
    return out


def remove_near(task_id: str, member_id: Any) -> None:
    member = _member(task_id, member_id)
    near = os.path.join(folder(task_id, member["id"]), "near.png")
    if os.path.isfile(near):
        os.remove(near)


def _someone(task_id: str) -> Optional[dict]:
    rigged = rig.rigged_members(task_id)
    return rigged[0] if rigged else None


def test_still(task_id: str, member_id: Any) -> str:
    """Blender renders the place with a rigged person in front; the middle
    frame is kept as test.png. Slow: the queue runs it."""
    member = _member(task_id, member_id)
    person = _someone(task_id)
    if person is None:
        raise PlaceError("rig a person of the cast first: the test shows one in front")
    work = tempfile.mkdtemp(prefix="place_test_")
    try:
        scene = {
            "fps": 12, "resolution": [1280, 720], "seed": 1, "duration": 1.0,
            "background": layers(task_id, member["id"]),
            "characters": [{"id": person["id"], "path": person["folder"], "x": -1.5,
                            "ground": -5.0, "height": 7.5, "idle": False, "blink": False}],
            "camera": [{"t": 0, "x": 0, "y": 0, "zoom": 1.0}],
        }
        path = os.path.join(work, "scene.json")
        with open(path, "w", encoding="utf-8") as handle:
            json.dump(scene, handle)
        video = os.path.join(work, "test.mp4")
        try:
            blender.render(path, video, samples=16)
        except blender.BlenderError as exc:
            raise PlaceError(str(exc)) from exc
        target = os.path.join(folder(task_id, member["id"]), "test.png")
        subprocess.run([utils.get_ffmpeg_binary(), "-loglevel", "error", "-y", "-ss", "0.5",
                        "-i", video, "-frames:v", "1", target], check=True)
    finally:
        shutil.rmtree(work, ignore_errors=True)
    return f"test still rendered with {person['name']}"


def describe(task_id: str, member_id: str, endpoint: str = "") -> dict:
    def url(name: str) -> str:
        path = os.path.join(folder(task_id, member_id), name)
        if not os.path.isfile(path):
            return ""
        base = (endpoint or "").rstrip("/")
        return (f"{base}/tasks/{task_id}/{FOLDER.replace(os.sep, '/')}/{member_id}/{name}"
                f"?v={int(os.path.getmtime(path))}")

    return {"near": url("near.png"), "test": url("test.png")}


def approved_places(task_id: str) -> list[dict]:
    """The approved places of the cast, for the scene writer."""
    return [{"id": one["id"], "name": one["name"], "description": one["description"]}
            for one in cast.members(task_id) if one["kind"] == "place" and one["approved"]]


def has_far(task_id: str, member_id: str) -> bool:
    return os.path.isfile(os.path.join(folder(task_id, member_id), "far.png"))


def near_share(task_id: str, member_id: str) -> Optional[float]:
    near = os.path.join(folder(task_id, member_id), "near.png")
    if not os.path.isfile(near):
        return None
    alpha = np.asarray(Image.open(near).getchannel("A"))
    return float((alpha > 0).mean())
