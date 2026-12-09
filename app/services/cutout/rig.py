"""A cast member rigged for Blender: its parts, joints and test.

Each person of a cutout video's cast is made once into a puppet:

1. **Prepare** (``prepare``): from the member's approved picture, the figure is
   found and three cuts (neck, shoulders) and the pivots are proposed
   (``parts.propose_cuts``).
2. **Adjust** (``adjust``): the user moves the cuts (polylines, to go around a
   beard or up a wide sleeve) and the pivots (by clicking on the picture).
   They are saved in ``rig.json``: the split is made again from them, the
   same way, whenever it is needed. These are the "saved masks".
3. **Fill** (``fill``, queued: it uses the image server): one edit of the
   picture by Qwen-Image-Edit, "remove the head and both arms", moved back
   onto the original (``overlays.estimate_shift``). It shows what the head and
   arms hid: the collar, the shoulders. Without it the body is stretched into
   those places from its own edge (``_smear``), which is enough for small
   turns.
4. **Build** (``build``): the parts as full-canvas RGBA pictures of one size,
   ``character.json`` for the renderer, and a preview with each part tinted.
5. **Test** (``render_test``, queued: Blender uses the card): each part turned
   to +30 and -30 degrees in turn, as a short video. No holes and joints that
   turn about the right point mean the rig is right.

Where it lives: ``<task>/cutout/characters/<member>/``. A member drawn again
gets a new rig: ``rig.json`` names the picture it was made from.
"""

from __future__ import annotations

import base64
import io
import json
import math
import os
import shutil
import time
from typing import Any, Optional

import numpy as np
from loguru import logger
from PIL import Image, ImageDraw

from app.services import cast, material, task_artifacts
from app.services.cutout import blender, overlays, parts
from app.services.scene_manifest import SceneError
from app.utils import utils

FOLDER = os.path.join("cutout", "characters")
RIG = "rig.json"
CHARACTER = "character.json"
FILLED = "filled.png"
PREVIEW = "preview.png"
TEST = "rig_test.mp4"
#: The renderer's stacking order: the arms over the body, the head between.
Z = {"body": 0, "arm_r": 1, "head": 2, "arm_l": 3}
#: How far the body is stretched into the places the parts covered, when it
#: has not been filled, as a share of the picture's width.
SMEAR = 0.05
#: The colour of the outline drawn along the body's side under an arm.
OUTLINE = (24.0, 20.0, 20.0)
#: How far a part turns in the rig test, and for how long each way.
TEST_DEGREES = 30
TEST_SECONDS = 1.4

FILL_INSTRUCTION = (
    "Change Picture 1: remove this person's head, with the hair, the beard and"
    " anything worn on the head. Keep everything else exactly as it is: the same"
    " body, arms, hands, clothes, colours, black outlines, style, position, framing"
    " and plain light grey background. Where the head and beard were, show the"
    " top of the clothes with the neckline, closed with the same black outline."
)


class RigError(SceneError):
    """The rig cannot be made as asked. Says what to do."""


# ---------------------------------------------------------------------------
# Where things are
# ---------------------------------------------------------------------------


def folder(task_id: str, member_id: str) -> str:
    return os.path.join(utils.task_dir(str(task_id)), FOLDER, str(member_id))


def _path(task_id: str, member_id: str, name: str) -> str:
    return os.path.join(folder(task_id, member_id), name)


def file_url(task_id: str, member_id: str, name: str, endpoint: str = "") -> str:
    """The file through the task folder's own static route, with its time, so
    a rebuilt file is not shown from the cache."""
    path = _path(task_id, member_id, name)
    if not os.path.isfile(path):
        return ""
    stamp = int(os.path.getmtime(path))
    base = (endpoint or "").rstrip("/")
    return f"{base}/tasks/{task_id}/{FOLDER.replace(os.sep, '/')}/{member_id}/{name}?v={stamp}"


def _member(task_id: str, member_id: Any) -> dict:
    member = cast._find(cast.members(task_id), member_id)
    if member["kind"] != "character":
        raise RigError(f"{member['name']} is a {member['kind']}; only people are rigged")
    if not member["file"] or not member["approved"]:
        raise RigError(f"approve a picture of {member['name']} first: the rig is made from it")
    return member


def _source(task_id: str, member: dict) -> Image.Image:
    return Image.open(cast.picture_path(task_id, member["file"])).convert("RGB")


def _read(task_id: str, member_id: str) -> Optional[dict]:
    try:
        with open(_path(task_id, member_id, RIG), encoding="utf-8") as handle:
            rig = json.load(handle)
    except (OSError, ValueError):
        return None
    return rig if isinstance(rig, dict) else None


def _write(task_id: str, member_id: str, rig: dict) -> None:
    os.makedirs(folder(task_id, member_id), exist_ok=True)
    path = _path(task_id, member_id, RIG)
    with open(path + ".part", "w", encoding="utf-8") as handle:
        json.dump(rig, handle, indent=2)
    os.replace(path + ".part", path)


# ---------------------------------------------------------------------------
# Prepare, adjust, describe
# ---------------------------------------------------------------------------


def _default_pivot(part: str, line: list, figure: np.ndarray) -> list[int]:
    """Where a part turns when nobody said: the neck between the cut's ends;
    a shoulder at the highest point of its cut inside the figure, a little in."""
    if part == "head":
        (x0, y0), (x1, y1) = line[0], line[-1]
        return [int((x0 + x1) / 2), int((y0 + y1) / 2)]
    mask = parts._cut_line(figure.shape, line) & figure
    ys, xs = np.nonzero(mask)
    if not len(ys):
        return [int(line[-1][0]), int(line[-1][1])]
    top = int(np.argmin(ys))
    cx, cy = xs.mean(), ys.mean()
    return [int(xs[top] + 0.25 * (cx - xs[top])), int(ys[top] + 0.25 * (cy - ys[top]))]


def prepare(task_id: str, member_id: Any, *, again: bool = False) -> dict:
    """The member's rig, proposed from its picture if it has none yet (or the
    picture changed, or ``again``). Returns ``describe``."""
    member = _member(task_id, member_id)
    rig = _read(task_id, member["id"])
    if rig and rig.get("source") == member["file"] and not again:
        return describe(task_id, member["id"])
    image = _source(task_id, member)
    figure = parts.silhouette(image)
    proposed = parts.propose_cuts(figure)
    pivots = dict(proposed["pivots"])
    for part, line in proposed["cuts"].items():
        pivots.setdefault(part, _default_pivot(part, line, figure))
    if again and rig and rig.get("source") == member["file"]:
        # Proposed again: the fill made from this picture still holds.
        pass
    else:
        shutil.rmtree(folder(task_id, member["id"]), ignore_errors=True)
    rig = {
        "member": member["id"],
        "source": member["file"],
        "canvas": [image.width, image.height],
        "cuts": proposed["cuts"],
        "pivots": pivots,
        "notes": proposed["notes"],
        "filled": "",
        "built": False,
        "made": time.time(),
    }
    _write(task_id, member["id"], rig)
    try:
        build(task_id, member["id"])
    except RigError as exc:
        logger.info(f"the proposed rig of {member['name']} does not split yet: {exc}")
    return describe(task_id, member["id"])


def adjust(task_id: str, member_id: Any, *, cuts: Any = None, pivots: Any = None) -> dict:
    """Saves the cuts and pivots the user set, and builds the parts from them."""
    member = _member(task_id, member_id)
    rig = _read(task_id, member["id"])
    if not rig or rig.get("source") != member["file"]:
        raise RigError(f"{member['name']} has no rig for this picture yet; prepare it first")
    width, height = rig["canvas"]

    def inside(point) -> list[int]:
        x, y = int(round(float(point[0]))), int(round(float(point[1])))
        # A cut may start a little outside the picture, to cross the outline.
        if not (-50 <= x <= width + 50 and -50 <= y <= height + 50):
            raise RigError(f"the point {x}, {y} is outside the picture")
        return [x, y]

    if cuts is not None:
        if not isinstance(cuts, dict):
            raise RigError("cuts are {part: [[x, y], ...]}")
        cleaned = {}
        for part, line in cuts.items():
            if part not in parts.LIMBS:
                raise RigError(f"there is no part {part!r}; the cuts are {', '.join(parts.LIMBS)}")
            try:
                cleaned[part] = [inside(p) for p in parts.clean_line(line)]
            except (parts.SplitError, TypeError, ValueError, IndexError) as exc:
                raise RigError(f"{part}: {exc}") from exc
        rig["cuts"] = cleaned
    if pivots is not None:
        if not isinstance(pivots, dict):
            raise RigError("pivots are {part: [x, y]}")
        for part, point in pivots.items():
            if part not in parts.PARTS:
                raise RigError(f"there is no part {part!r}")
            try:
                rig["pivots"][part] = inside(point)
            except (TypeError, ValueError, IndexError) as exc:
                raise RigError(f"{part}: a pivot is [x, y]") from exc
    rig["built"] = False
    _write(task_id, member["id"], rig)
    build(task_id, member["id"])
    return describe(task_id, member["id"])


def describe(task_id: str, member_id: Any, endpoint: str = "") -> dict:
    """The rig for the editor: the picture, the cuts and pivots, the files."""
    member = cast._find(cast.members(task_id), member_id)
    rig = _read(task_id, member["id"]) or {}
    current = rig.get("source") == member["file"] and bool(member["file"])
    return {
        "member": member["id"],
        "name": member["name"],
        "ready": current,
        "picture": cast.picture_url(task_id, member["file"], endpoint),
        "canvas": rig.get("canvas") if current else None,
        "cuts": rig.get("cuts", {}) if current else {},
        "pivots": rig.get("pivots", {}) if current else {},
        "notes": rig.get("notes", []) if current else [],
        "error": rig.get("error", "") if current else "",
        "built": bool(rig.get("built")) and current,
        "filled": rig.get("filled", "") if current else "",
        "preview": file_url(task_id, member["id"], PREVIEW, endpoint) if current else "",
        "test": file_url(task_id, member["id"], TEST, endpoint) if current else "",
        "parts": list(parts.PARTS),
        "blink": rig.get("blink") if current else None,
        "face": rig.get("face", "") if current else "",
        "poses": _poses(task_id, member["id"], endpoint) if current else [],
        "blink_preview": file_url(task_id, member["id"], "blink_preview.png", endpoint)
        if current else "",
    }


def _poses(task_id: str, member_id: str, endpoint: str) -> list[dict]:
    from app.services.cutout import poses

    return poses.describe(task_id, member_id, endpoint)


def character_folder(task_id: str, member_id: str) -> str:
    """The folder a scene names for this member (it holds character.json),
    or raises when the member is not rigged."""
    rig = _read(task_id, member_id)
    if not rig or not rig.get("built"):
        raise RigError(f"{member_id} is not rigged yet")
    return folder(task_id, member_id)


# ---------------------------------------------------------------------------
# Building the parts
# ---------------------------------------------------------------------------


def _smear(rgb: np.ndarray, known: np.ndarray, wanted: np.ndarray, steps: int) -> np.ndarray:
    """``rgb`` with the ``wanted`` pixels coloured from the nearest ``known``
    ones, a ring at a time. What is not reached in ``steps`` rings stays."""
    out = rgb.astype(np.float32).copy()
    have = known.copy()
    for _ in range(steps):
        todo = wanted & ~have
        if not todo.any():
            break
        total = np.zeros_like(out)
        count = np.zeros(have.shape, np.float32)
        for dy, dx in ((1, 0), (-1, 0), (0, 1), (0, -1)):
            shifted = np.roll(np.roll(have, dy, 0), dx, 1)
            colours = np.roll(np.roll(out, dy, 0), dx, 1)
            total += colours * shifted[..., None]
            count += shifted
        grow = todo & (count > 0)
        out[grow] = total[grow] / count[grow][:, None]
        have |= grow
    return out


def _cuts_near(shape, cuts: dict, reach: int) -> np.ndarray:
    near = np.zeros(shape, bool)
    for line in cuts.values():
        near |= parts._cut_line(shape, line)
    return parts._near(near, reach)


def _shoulder_cap(rig: dict, part: str, figure: np.ndarray) -> np.ndarray:
    """A round of the shoulder about the arm's joint, drawn with the arm: as the
    arm turns, the round turns on itself and the arm's straight cut never shows
    as an edge on the body. As wide as the joint is far from the cut, and some."""
    pivot = rig["pivots"].get(part)
    line = rig["cuts"].get(part)
    if not pivot or not line:
        return np.zeros_like(figure)
    px, py = pivot
    near = min(math.hypot(px - x, py - y) for x, y in _densify(line))
    radius = max(10.0, 1.5 * near)
    h, w = figure.shape
    ys, xs = np.ogrid[:h, :w]
    return ((xs - px) ** 2 + (ys - py) ** 2 <= radius ** 2) & figure


def _densify(line, step: float = 4.0) -> list[tuple[float, float]]:
    points = []
    for (x0, y0), (x1, y1) in zip(line, line[1:]):
        n = max(1, int(math.hypot(x1 - x0, y1 - y0) / step))
        points += [(x0 + (x1 - x0) * k / n, y0 + (y1 - y0) * k / n) for k in range(n + 1)]
    return points


def _hands_back(masks: dict, rgb: np.ndarray, width: int, pivots: dict) -> None:
    """Moves to its arm a hand the body holds.

    A hand hanging by the robe touches it below where the arm's cut ends, so
    the split leaves the fingers on the body: when the arm rises they stay,
    a second hand at the hip. The hand is told by its colour: the colour of
    the arm's own lowest part (its hand). A piece of the body in that colour,
    touching the arm, lower than its shoulder, goes to the arm, with the
    outline round it."""
    reach = max(10, int(0.03 * width))
    dark = rgb.max(-1) < 90
    for part in ("arm_l", "arm_r"):
        if part not in masks or not masks[part].any():
            continue
        arm = masks[part]
        ys = np.nonzero(arm.any(1))[0]
        low = arm.copy()
        low[: int(ys.max() - 0.15 * (ys.max() - ys.min()))] = False
        tone = rgb[low & ~dark]
        if not len(tone):
            continue
        hand = np.median(tone, axis=0)
        alike = np.abs(rgb - hand).sum(-1) < 75
        candidates = masks["body"] & alike
        touching = parts._near(arm, 3)
        shoulder = (pivots.get(part) or [0, 0])[1]
        for piece in _pieces(candidates):
            if piece.sum() < 30 or not (piece & touching).any():
                continue
            if np.nonzero(piece)[0].mean() <= shoulder:
                continue
            whole = piece | (parts._near(piece, 4) & masks["body"] & dark)
            masks[part] = masks[part] | whole
            masks["body"] = masks["body"] & ~whole
    # What the hand leaves cut off from the body (a fingertip's outline) goes
    # with the nearest arm too: on the body it would hang in the air.
    arms = [p for p in ("arm_l", "arm_r") if p in masks]
    pieces = _pieces(masks["body"])
    if len(pieces) > 1 and arms:
        main = max(pieces, key=lambda p: int(p.sum()))
        for piece in pieces:
            if piece is main:
                continue
            around = parts._near(piece, reach)
            owner = max(arms, key=lambda p: int((masks[p] & around).sum()))
            if (masks[owner] & around).any():
                masks[owner] = masks[owner] | piece
                masks["body"] = masks["body"] & ~piece


def _pieces(mask: np.ndarray) -> list[np.ndarray]:
    left = mask.copy()
    found = []
    while left.any():
        ys, xs = np.nonzero(left)
        piece = parts._flood(left, (int(xs[0]), int(ys[0])))
        left &= ~piece
        found.append(piece)
    return found


def build(task_id: str, member_id: Any) -> dict:
    """The parts, character.json and the preview, from the saved rig."""
    member = _member(task_id, member_id)
    rig = _read(task_id, member["id"])
    if not rig or rig.get("source") != member["file"]:
        raise RigError(f"{member['name']} has no rig for this picture yet")
    image = _source(task_id, member)
    figure = parts.silhouette(image)
    try:
        masks = parts.split(image, figure, rig["cuts"], rig["pivots"].get("body"))
    except parts.SplitError as exc:
        rig["built"], rig["error"] = False, str(exc)
        _write(task_id, member["id"], rig)
        parts.preview(image, {"body": figure}, rig).save(_path(task_id, member["id"], PREVIEW))
        raise RigError(str(exc)) from exc

    rgb = np.asarray(image).astype(np.float32)
    _hands_back(masks, rgb, image.width, rig["pivots"])
    body_rgb = rgb.copy()
    body_mask = masks["body"].copy()
    # Under the head: the neckline, as the fill drew it, or the clothes
    # stretched up into it. (Not under the arms: an edit model asked to
    # take the arms away draws them again, bare or in other sleeves.)
    if "head" in masks:
        head = masks["head"]
        filled_path = _path(task_id, member["id"], FILLED)
        if rig.get("filled") and os.path.isfile(filled_path):
            filled = Image.open(filled_path).convert("RGB")
            under = head & parts.silhouette(filled) & parts._near(masks["body"], max(8, int(0.08 * image.width)))
            body_rgb[under] = np.asarray(filled).astype(np.float32)[under]
        else:
            reach = max(8, int(SMEAR * image.width))
            under = head & _cuts_near(figure.shape, {"head": rig["cuts"]["head"]}, reach)
            # Stretched from the clothes' own colours: the outline along the
            # cut, spread inward, would paint the hole black.
            light = rgb.max(-1) > 70
            body_rgb = _smear(rgb, masks["body"] & light, under, reach * 2)
        body_mask |= under
    # Under each arm: the side of the body, closed with an outline. It lies
    # under the arm, so it shows only when the arm swings away from the body.
    line = max(3, int(0.006 * image.width))
    for part in ("arm_l", "arm_r"):
        if part in masks:
            edge = masks[part] & parts._near(masks["body"], line) & ~body_mask
            body_rgb[edge] = OUTLINE
            body_mask |= edge

    out = folder(task_id, member["id"])
    os.makedirs(out, exist_ok=True)
    body_image = Image.fromarray(body_rgb.clip(0, 255).astype(np.uint8))
    parts.layer(body_image, body_mask).save(os.path.join(out, "body.png"))
    for part in parts.LIMBS:
        if part in masks:
            mask = masks[part]
            if part != "head":
                free = figure & ~masks["head"] if "head" in masks else figure
                # A little over the body along its cut too: two soft edges
                # side by side show a light seam.
                mask = mask | _shoulder_cap(rig, part, free) | (parts._near(mask, 2) & free)
            parts.layer(image, mask).save(os.path.join(out, f"{part}.png"))

    width, height = image.size
    listed = []
    for part in sorted((p for p in parts.PARTS if p in masks), key=lambda p: Z[p]):
        entry = {"id": part, "image": f"{part}.png", "z": Z[part],
                 "pivot": rig["pivots"].get(part) or _default_pivot(part, rig["cuts"][part], figure)}
        if part != "body":
            entry["parent"] = "body"
        listed.append(entry)
    character = {
        "name": member["name"],
        "canvas": [width, height],
        "parts": listed,
        "breathe_part": "body",
        "talk_part": "head",
        "source": member["file"],
    }
    blink = os.path.join(out, "overlays", "eyes_closed.png")
    if os.path.isfile(blink) and "head" in masks:
        character["face"] = {"parent": "head", "eyes_closed": "overlays/eyes_closed.png"}
    rig["face"] = ""
    if "head" in masks:
        # Blender's own face (pupils, lids, mouth, brows) when the eyes are
        # found; otherwise the face stays as drawn.
        from app.services.cutout import face

        try:
            character = face.apply(out, character)
            kit = character["face"]["kit"]
            rig["face"] = "eyes" + (", mouth" if kit["mouth"] else "") + (
                ", brows" if all(kit["brows"]) else "")
        except face.FaceError as exc:
            logger.info(f"{member['name']} keeps the drawn face: {exc}")
    with open(os.path.join(out, CHARACTER), "w", encoding="utf-8") as handle:
        json.dump(character, handle, indent=2)
    parts.preview(image, masks, rig).save(os.path.join(out, PREVIEW))
    rig["built"], rig["error"] = True, ""
    rig["sizes"] = {part: int(mask.sum()) for part, mask in masks.items()}
    _write(task_id, member["id"], rig)
    return character


# ---------------------------------------------------------------------------
# Filling what the parts hide (the image server)
# ---------------------------------------------------------------------------


def edit_picture(data: bytes, instruction: str) -> bytes:
    """One edit of a picture by the image server's reference model, at the
    picture's own size. Raises RigError with the server's reason."""
    try:
        endpoint, model = material._openai_image_endpoint()
    except ValueError as exc:
        raise RigError(str(exc).strip("\n #")) from exc
    with Image.open(io.BytesIO(data)) as opened:
        size = f"{opened.width}x{opened.height}"
    payload = {"model": model, "n": 1, "size": size, "prompt": instruction,
               "references": [base64.b64encode(data).decode("ascii")]}
    raw, failure = material._request_openai_image(endpoint, payload)
    if raw is None:
        raise RigError(f"the image server did not edit the picture: {failure}")
    return raw


def aligned(original: Image.Image, edited: Image.Image) -> Image.Image:
    """``edited`` moved back onto ``original``: an edit model redraws the whole
    picture a pixel or two off."""
    if edited.size != original.size:
        edited = edited.resize(original.size, Image.LANCZOS)
    a = np.asarray(original.convert("RGBA")).astype(np.float32) / 255
    b = np.asarray(edited.convert("RGBA")).astype(np.float32) / 255
    dy, dx = overlays.estimate_shift(a, b)
    if abs(dy) > 24 or abs(dx) > 24:
        dy = dx = 0
    moved = overlays.shift(b, dy, dx)
    # What the shift leaves empty at the edge is the backdrop.
    empty = moved[..., 3] == 0
    moved[empty] = a[empty]
    return Image.fromarray((moved[..., :3] * 255).round().astype(np.uint8))


def fill(task_id: str, member_id: Any) -> dict:
    """Asks the image server for the picture without the head and arms, and
    builds the parts with it. Slow: the queue runs it."""
    member = _member(task_id, member_id)
    rig = _read(task_id, member["id"])
    if not rig or rig.get("source") != member["file"]:
        raise RigError(f"{member['name']} has no rig for this picture yet; prepare it first")
    with open(cast.picture_path(task_id, member["file"]), "rb") as handle:
        data = handle.read()
    logger.info(f"filling what the parts of {member['name']} hide ({task_id})")
    edited = Image.open(io.BytesIO(edit_picture(data, FILL_INSTRUCTION))).convert("RGB")
    original = Image.open(io.BytesIO(data)).convert("RGB")
    result = aligned(original, edited)
    # An edit that left the head or arms where they were did nothing useful.
    masks = parts.split(original, parts.silhouette(original), rig["cuts"], rig["pivots"].get("body"))
    limbs = np.zeros(masks["body"].shape, bool)
    for part in parts.LIMBS:
        if part in masks:
            limbs |= masks[part]
    # How much of the head and arms the edit left as they were: an edit that
    # did not remove them shows the same pixels there.
    before = np.asarray(original).astype(np.int16)
    after = np.asarray(result).astype(np.int16)
    same = np.abs(before - after).max(-1) < 24
    kept = (limbs & same).sum() / max(1, limbs.sum())
    result.save(_path(task_id, member["id"], FILLED))
    rig = _read(task_id, member["id"]) or rig
    rig["filled"] = FILLED
    rig["fill_kept"] = round(float(kept), 3)
    _write(task_id, member["id"], rig)
    build(task_id, member["id"])
    if kept > 0.6:
        logger.warning(f"the fill of {member['name']} kept {kept:.0%} of the head and arms: "
                       "the edit may have left them in place")
    return describe(task_id, member["id"])


def forget_fill(task_id: str, member_id: Any) -> dict:
    """Builds without the fill again (the body stretched instead)."""
    member = _member(task_id, member_id)
    rig = _read(task_id, member["id"])
    if rig:
        rig["filled"] = ""
        _write(task_id, member["id"], rig)
        build(task_id, member["id"])
    return describe(task_id, member["id"])


# ---------------------------------------------------------------------------
# The rig test (Blender)
# ---------------------------------------------------------------------------


def _backdrop(path: str) -> None:
    """A plain paper-coloured backdrop with a floor line, for the test."""
    picture = Image.new("RGB", (1920, 1080), (238, 230, 214))
    ImageDraw.Draw(picture).rectangle([0, 860, 1920, 1080], fill=(214, 200, 176))
    picture.save(path)


def test_scene(task_id: str, member_id: str) -> str:
    """Writes the rig test's scene JSON and returns its path: each part
    turned to +30 then -30 degrees, one after another."""
    character = character_folder(task_id, member_id)
    with open(os.path.join(character, CHARACTER), encoding="utf-8") as handle:
        listed = [part["id"] for part in json.load(handle)["parts"]]
    order = [p for p in ("head", "arm_l", "arm_r", "body") if p in listed]
    gestures = []
    t = 0.6
    for part in order:
        for sign in (1, -1):
            gestures.append({"t": round(t, 2), "part": part, "rotate": sign * TEST_DEGREES,
                             "in": 0.35, "hold": 0.5, "out": 0.35})
            t += TEST_SECONDS
    work = os.path.join(character, "test")
    os.makedirs(work, exist_ok=True)
    _backdrop(os.path.join(work, "backdrop.png"))
    scene = {
        "fps": 12, "resolution": [1280, 720], "style": "smooth", "seed": 1,
        "duration": round(t + 0.6, 2),
        "background": [{"image": "backdrop.png", "depth": 4, "blur": 0, "overscan": 1.3}],
        "characters": [{"id": member_id, "path": character, "x": 0, "ground": -4.4,
                        "height": 8.0, "idle": False, "blink": False, "breathe": False,
                        "gestures": gestures}],
        "camera": [{"t": 0, "x": 0, "y": 0, "zoom": 1.0}],
    }
    path = os.path.join(work, "scene.json")
    with open(path, "w", encoding="utf-8") as handle:
        json.dump(scene, handle, indent=2)
    return path


def render_test(task_id: str, member_id: Any) -> dict:
    """Renders the rig test to ``rig_test.mp4``. Slow: the queue runs it."""
    member = _member(task_id, member_id)
    scene = test_scene(task_id, member["id"])
    try:
        blender.render(scene, _path(task_id, member["id"], TEST), samples=16)
    except blender.BlenderError as exc:
        raise RigError(str(exc)) from exc
    return describe(task_id, member["id"])


def rigged_members(task_id: str) -> list[dict]:
    """The people of the cast whose rig is built for their current picture."""
    found = []
    for member in cast.members(task_id):
        if member["kind"] != "character":
            continue
        rig = _read(task_id, member["id"])
        if rig and rig.get("built") and rig.get("source") == member["file"]:
            found.append({"id": member["id"], "name": member["name"],
                          "description": member["description"],
                          "folder": folder(task_id, member["id"])})
    return found


def has_task(task_id: str) -> bool:
    return bool(task_artifacts.read_script_data(task_id))
