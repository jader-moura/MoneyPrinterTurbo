"""More poses of a cast member: lying asleep, sitting, kneeling.

The rig (``rig``) is the person standing, front on, in parts. A story also
has them lie down to sleep, sit, kneel to pray; those are drawings of their
own. The image server's edit model redraws the approved picture of the person
in the new pose (the picture is its reference, so it is the same person in
the same clothes and style), on the plain backdrop, and the figure is cut out
(``parts.silhouette``).

A pose is one layer: it breathes and sways a little, it does not gesture.
Its ``character.json`` is the renderer's, with one part, cropped to the
figure so the bottom of the picture is where it touches the ground, and
``size``: how big the figure is against the person standing (``SIZE``), so
the composer can draw them at the same scale (``height_for``).

Where it lives: ``<task>/cutout/characters/<member>/poses/<pose>/``
(pose.png, character.json, raw.png).
"""

from __future__ import annotations

import base64
import io
import json
import os
from typing import Any, Optional

import numpy as np
from loguru import logger
from PIL import Image

from app.services import cast, material
from app.services.cutout import parts, rig
from app.services.scene_manifest import SceneError

#: What each pose is, as the edit model is told it.
POSES = {
    "lying": ("lying down asleep on a simple sleeping mat on the floor, on their back, seen"
              " from the side, the head on the left and the feet on the right, eyes closed,"
              " the body stretched out flat and the arms resting along it", "1536x864"),
    "sitting": ("sitting on a low wooden stool, seen from the front, hands resting on the"
                " knees, eyes open", "864x1536"),
    "kneeling": ("kneeling on the ground to pray, seen from the front, hands pressed together"
                 " in front of the chest, eyes closed", "864x1536"),
}
#: How big each pose's figure is against the standing person: which side of
#: its box ("w" or "h") and that side's length as a share of standing height.
SIZE = {"lying": ("w", 0.95), "sitting": ("h", 0.70), "kneeling": ("h", 0.74)}

INSTRUCTION = (
    "Picture 1 shows a person. Draw this same person, with the same face, hair,"
    " clothes, colours, black outlines and flat cartoon style, {pose}. Only this one"
    " person, whole, nothing cut off at the edges, no shadow, on a plain solid light"
    " grey background."
)


class PoseError(SceneError):
    pass


def folder(task_id: str, member_id: str, pose: str) -> str:
    return os.path.join(rig.folder(task_id, member_id), "poses", pose)


def drawn(task_id: str, member_id: str) -> list[str]:
    """The poses this member has, standing first when rigged."""
    found = ["standing"] if os.path.isfile(os.path.join(rig.folder(task_id, member_id),
                                                        rig.CHARACTER)) else []
    for pose in POSES:
        if os.path.isfile(os.path.join(folder(task_id, member_id, pose), "character.json")):
            found.append(pose)
    return found


def _standing_height_px(task_id: str, member_id: str) -> tuple[int, int]:
    """The standing figure's height in its picture, and the picture's height."""
    character = json.load(open(os.path.join(rig.folder(task_id, member_id), rig.CHARACTER),
                               encoding="utf-8"))
    body = Image.open(os.path.join(rig.folder(task_id, member_id), "body.png"))
    alpha = np.zeros((body.height, body.width), bool)
    for part in character["parts"]:
        alpha |= np.asarray(Image.open(os.path.join(rig.folder(task_id, member_id), part["image"]))
                            .getchannel("A")) > 127
    ys = np.nonzero(alpha.any(1))[0]
    return int(ys.max() - ys.min() + 1), body.height


def height_for(task_id: str, member_id: str, pose: str, standing_height: float) -> float:
    """The renderer's ``height`` (units for the whole canvas) that draws this
    pose at the scale of the person standing ``standing_height`` units tall
    (for its whole canvas)."""
    if pose == "standing":
        return standing_height
    figure_px, canvas_px = _standing_height_px(task_id, member_id)
    person = standing_height * figure_px / canvas_px  # the person's height in units
    character = json.load(open(os.path.join(folder(task_id, member_id, pose), "character.json"),
                               encoding="utf-8"))
    side, share = SIZE[pose]
    width, height = character["canvas"]
    box_w, box_h = character["figure"]
    units_per_px = person * share / (box_w if side == "w" else box_h)
    return units_per_px * height


def draw(task_id: str, member_id: Any, pose: str) -> str:
    """Draws ``pose`` of the member from their approved picture. Slow: the queue runs it."""
    if pose not in POSES:
        raise PoseError(f"there is no pose {pose!r}; the poses are {', '.join(POSES)}")
    member = rig._member(task_id, member_id)
    if not member["file"] or not member["approved"]:
        raise PoseError(f"approve a picture of {member['name']} first")
    if "standing" not in drawn(task_id, member["id"]):
        raise PoseError(f"rig {member['name']} first: a pose is drawn at the rig's scale")
    with open(cast.picture_path(task_id, member["file"]), "rb") as handle:
        data = handle.read()
    what, size = POSES[pose]
    try:
        endpoint, model = material._openai_image_endpoint()
    except ValueError as exc:
        raise PoseError(str(exc).strip("\n #")) from exc
    payload = {"model": model, "n": 1, "size": size, "prompt": INSTRUCTION.format(pose=what),
               "references": [base64.b64encode(data).decode("ascii")]}
    raw, failure = material._request_openai_image(endpoint, payload)
    if raw is None:
        raise PoseError(f"the image server did not draw {member['name']} {pose}: {failure}")
    out = folder(task_id, member["id"], pose)
    os.makedirs(out, exist_ok=True)
    picture = Image.open(io.BytesIO(raw)).convert("RGB")
    picture.save(os.path.join(out, "raw.png"))
    return cut(task_id, member["id"], pose, picture)


def cut(task_id: str, member_id: str, pose: str, picture: Image.Image) -> str:
    """The figure out of ``picture``, cropped to it, and its character.json."""
    figure = parts.silhouette(picture)
    pieces = []
    left = figure.copy()
    while left.any():
        ys, xs = np.nonzero(left)
        piece = parts._flood(left, (int(xs[0]), int(ys[0])))
        left &= ~piece
        pieces.append(piece)
    if not pieces:
        raise PoseError("the drawing has no figure on its backdrop; draw it again")
    biggest = max(pieces, key=lambda p: int(p.sum()))
    # The person and whatever touches them (the mat); specks far off go.
    keep = np.zeros_like(figure)
    for piece in pieces:
        if piece.sum() >= 0.02 * biggest.sum():
            keep |= piece
    if keep.mean() < 0.03:
        raise PoseError("the figure in the drawing is too small; draw it again")
    ys, xs = np.nonzero(keep)
    pad = 6
    x0, y0 = max(0, xs.min() - pad), max(0, ys.min() - pad)
    x1, y1 = min(picture.width, xs.max() + 1 + pad), int(ys.max()) + 1
    layer = parts.layer(picture, keep).crop((x0, y0, x1, y1))
    out = folder(task_id, member_id, pose)
    layer.save(os.path.join(out, "pose.png"))
    w, h = layer.size
    character = {
        "name": f"{member_id} {pose}", "canvas": [w, h], "pose": pose,
        "figure": [int(xs.max() - xs.min() + 1), int(ys.max() - ys.min() + 1)],
        "parts": [{"id": "body", "image": "pose.png", "z": 0, "pivot": [w // 2, h]}],
        "breathe_part": "body", "talk_part": None,
    }
    with open(os.path.join(out, "character.json"), "w", encoding="utf-8") as handle:
        json.dump(character, handle, indent=2)
    logger.info(f"{member_id} drawn {pose} ({task_id})")
    return f"{pose} drawn"


def remove(task_id: str, member_id: str, pose: str) -> None:
    import shutil

    shutil.rmtree(folder(task_id, member_id, pose), ignore_errors=True)


def describe(task_id: str, member_id: str, endpoint: str = "") -> list[dict]:
    """Each pose: drawn or not, and its picture for the editor."""
    found = []
    for pose in POSES:
        path = os.path.join(folder(task_id, member_id, pose), "pose.png")
        url = ""
        if os.path.isfile(path):
            url = rig.file_url(task_id, member_id, f"poses/{pose}/pose.png", endpoint)
        found.append({"pose": pose, "picture": url})
    return found


def path(task_id: str, member_id: str, pose: str) -> Optional[str]:
    if pose == "standing":
        return rig.character_folder(task_id, member_id)
    where = folder(task_id, member_id, pose)
    return where if os.path.isfile(os.path.join(where, "character.json")) else None
