"""The face kit: a face Blender draws and moves, on the character's own head.

The cutout styles draw people with big round white eyes and black pupils,
a line for a mouth and two brows. Those are found on the head layer
(``find``) and taken off it (``apply``):

* the **pupils** are painted out of the eye whites: Blender draws them, so
  they can look about;
* Blender draws **eyelids** in the skin's colour over each eye white, so a
  blink, a sleepy look or eyes shut in sleep are a lid coming down, smooth;
* the **mouth** line is painted over with the skin: Blender draws a mouth
  whose shapes blend (a line, a smile, sad, open, an "O"), so it can smile,
  gasp and move with the words;
* the **brows** are cut out of the head into their own layers (``brow_l``,
  ``brow_r``, parts on the head): they keep the picture's own drawing and
  Blender raises and tilts them (surprised, sad, cross).

What cannot be found is left as drawn: a mouth hidden in a beard stays the
picture's (``kit["mouth"]`` is None), and so on. A head where the two eyes
are not found gets no kit at all: the character keeps its drawn face and the
picture blink.

The kit, in canvas pixels, goes into ``character.json`` as ``face.kit``;
``local_services/blender/render_scene.py`` builds it (``FaceKit``).
"""

from __future__ import annotations

import os
import shutil
from typing import Optional

import numpy as np
from PIL import Image, ImageFilter

from app.services.cutout import parts

#: The expressions a plan may ask for (render_scene.EXPRESSIONS draws them).
EXPRESSIONS = ("neutral", "happy", "sad", "surprised", "scared", "angry", "sleepy", "asleep",
               "worried")


class FaceError(ValueError):
    pass


def _components(mask: np.ndarray) -> list[np.ndarray]:
    left = mask.copy()
    found = []
    while left.any():
        ys, xs = np.nonzero(left)
        piece = parts._flood(left, (int(xs[0]), int(ys[0])))
        left &= ~piece
        found.append(piece)
    return found


def _box(mask: np.ndarray) -> tuple[int, int, int, int]:
    ys, xs = np.nonzero(mask)
    return int(xs.min()), int(ys.min()), int(xs.max()) + 1, int(ys.max()) + 1


def _fill(mask: np.ndarray) -> np.ndarray:
    """``mask`` with what it encloses."""
    x0, y0, x1, y1 = _box(mask)
    inside = np.pad(~mask[y0:y1, x0:x1], 1, constant_values=True)
    outside = parts._flood(inside, (0, 0))[1:-1, 1:-1]
    filled = np.zeros_like(mask)
    filled[y0:y1, x0:x1] = ~outside
    return filled


def _eyes(rgb: np.ndarray, alpha: np.ndarray, head_box) -> list[dict]:
    """The two eye whites: round, white, holding a dark pupil, side by side."""
    x0, y0, x1, y1 = head_box
    width = x1 - x0
    white = (rgb.min(-1) > 205) & alpha
    candidates = []
    # Small pieces of white are dropped before the flood fills: hair shine,
    # a highlight.
    for piece in _components(overlays_drop(white, 3)):
        area = int(piece.sum())
        if area < (0.035 * width) ** 2:
            continue
        bx0, by0, bx1, by1 = _box(piece)
        w, h = bx1 - bx0, by1 - by0
        if not (0.6 < w / max(h, 1) < 1.6) or w > 0.4 * width:
            continue
        disk = _fill(piece)
        disk_area = int(disk.sum())
        # Round: the disk fills most of its box (pi/4 for a circle).
        if disk_area < 0.6 * w * h:
            continue
        dark = disk & (rgb.max(-1) < 90)
        if dark.sum() < 0.04 * disk_area:
            continue
        ys, xs = np.nonzero(disk)
        dys, dxs = np.nonzero(dark)
        ring = _ring(rgb, xs.mean(), ys.mean(), np.sqrt(disk_area / np.pi))
        candidates.append({
            "ring": ring,
            "c": [round(float(xs.mean()), 1), round(float(ys.mean()), 1)],
            "r": round(float(np.sqrt(disk_area / np.pi)), 1),
            "pupil": [round(float(dxs.mean()), 1), round(float(dys.mean()), 1)],
            "pupil_r": round(float(np.sqrt(dark.sum() / np.pi)), 1),
            "_disk": disk,
        })
    # The pair: about the same size, about the same height, apart.
    best, score = None, None
    for i, a in enumerate(candidates):
        for b in candidates[i + 1:]:
            size = abs(a["r"] - b["r"]) / max(a["r"], b["r"])
            level = abs(a["c"][1] - b["c"][1]) / max(a["r"], b["r"])
            apart = abs(a["c"][0] - b["c"][0]) / max(a["r"], b["r"])
            if size > 0.3 or level > 0.6 or apart < 2.0:
                continue
            s = size + level - 0.01 * (a["r"] + b["r"])
            if score is None or s < score:
                best, score = (a, b), s
    if best is None:
        raise FaceError("the two eyes were not found on the head")
    return sorted(best, key=lambda e: e["c"][0])


def _ring(rgb: np.ndarray, cx: float, cy: float, r: float) -> float:
    """How thick the dark outline round an eye white is, in pixels: the median,
    over many directions, of the dark run met going out from the white."""
    h, w = rgb.shape[:2]
    runs = []
    for k in range(24):
        a = 2 * np.pi * k / 24
        dx, dy = np.cos(a), np.sin(a)
        run, started = 0, False
        for step in range(int(0.9 * r), int(1.9 * r)):
            x, y = int(round(cx + dx * step)), int(round(cy + dy * step))
            if not (0 <= x < w and 0 <= y < h):
                break
            dark = rgb[y, x].max() < 110
            if dark:
                run += 1
                started = True
            elif started:
                break
        runs.append(run)
    return round(float(np.median(runs)), 1)


def overlays_drop(mask: np.ndarray, size: int) -> np.ndarray:
    from app.services.cutout import overlays

    return overlays.drop_specks(mask, size)


def _skin(rgb: np.ndarray, alpha: np.ndarray, eyes: list[dict]) -> np.ndarray:
    """The skin's colour: the commonest colour of the face below the eyes."""
    r = max(e["r"] for e in eyes)
    cy = int(max(e["c"][1] for e in eyes) + 1.6 * r)
    cx0, cx1 = int(eyes[0]["c"][0]), int(eyes[1]["c"][0])
    patch = rgb[max(0, cy - int(r)):cy + int(r), cx0:cx1][alpha[max(0, cy - int(r)):cy + int(r), cx0:cx1]]
    patch = patch[(patch.max(-1) > 90) & (patch.min(-1) < 235)]
    if not len(patch):
        raise FaceError("no skin was found between the eyes")
    return np.median(patch, axis=0)


def _differs(rgb: np.ndarray, skin: np.ndarray) -> np.ndarray:
    return np.abs(rgb.astype(np.float32) - skin).sum(-1) > 90


def _mouth(rgb, alpha, eyes, skin) -> Optional[dict]:
    """The mouth line: below the nose, between the eyes, wider than tall, on skin."""
    r = max(e["r"] for e in eyes)
    left, right = eyes[0]["c"][0], eyes[1]["c"][0]
    top = int(max(e["c"][1] for e in eyes) + 1.9 * r)
    bottom = int(top + 3.2 * r)
    x0, x1 = int(left - 0.3 * r), int(right + 0.3 * r)
    region = np.zeros_like(alpha)
    region[top:bottom, x0:x1] = True
    dark = (rgb.max(-1) < 110) & alpha & region
    best = None
    for piece in _components(dark):
        bx0, by0, bx1, by1 = _box(piece)
        w, h = bx1 - bx0, by1 - by0
        if w < 0.6 * r or w < 2.2 * h:
            continue
        if bx0 <= x0 or bx1 >= x1 or by0 <= top or by1 >= bottom:
            continue  # it runs out of the region: a beard's outline, the jaw
        ring = parts._near(piece, int(0.3 * r)) & ~parts._near(piece, 2) & alpha
        on_skin = (~_differs(rgb, skin) & ring).sum() / max(1, ring.sum())
        if on_skin < 0.6:
            continue  # inside a beard or a moustache: leave it drawn
        if best is None or w > best[1]:
            best = (piece, w)
    if best is None:
        return None
    piece = best[0]
    ys, xs = np.nonzero(piece)
    bx0, by0, bx1, by1 = _box(piece)
    return {"c": [round(float((bx0 + bx1) / 2), 1), round(float(ys.mean()), 1)],
            "w": float(bx1 - bx0), "line": round(float(max(2.0, piece.sum() / (bx1 - bx0))), 1),
            "_mask": piece}


def _brow(rgb, alpha, eye, r, skin, head_top) -> Optional[dict]:
    """The brow over one eye: the widest thing on the skin above it that is
    not skin, wholly inside the space over the eye."""
    cx, cy = eye["c"]
    top, bottom = int(max(head_top, cy - 2.8 * r)), int(cy - 1.05 * r)
    x0, x1 = int(cx - 1.7 * r), int(cx + 1.7 * r)
    if bottom <= top:
        return None
    region = np.zeros_like(alpha)
    region[top:bottom, x0:x1] = True
    other = _differs(rgb, skin) & alpha & region
    best = None
    for piece in _components(other):
        bx0, by0, bx1, by1 = _box(piece)
        w = bx1 - bx0
        if w < 1.5 * r or bx0 <= x0 or bx1 >= x1 or by0 <= top:
            continue  # touches the hair or the edge: not a brow on its own
        if best is None or w > best[1]:
            best = (piece, w)
    if best is None:
        return None
    piece = best[0]
    ys, xs = np.nonzero(piece)
    if ys.mean() > cy - 1.5 * eye["r"]:
        return None  # a crease on the eye's own outline, not a brow over it
    return {"c": [round(float(xs.mean()), 1), round(float(ys.mean()), 1)], "_mask": piece}


def find(head: Image.Image) -> dict:
    """The face kit of a head layer (full canvas, RGBA), in canvas pixels.
    Raises FaceError when the eyes are not found."""
    rgba = np.asarray(head.convert("RGBA"))
    rgb, alpha = rgba[..., :3], rgba[..., 3] > 127
    if not alpha.any():
        raise FaceError("the head layer is empty")
    head_box = _box(alpha)
    eyes = _eyes(rgb, alpha, head_box)
    skin = _skin(rgb, alpha, eyes)
    r = max(e["r"] for e in eyes)
    mouth = _mouth(rgb, alpha, eyes, skin)
    brows = [_brow(rgb, alpha, eye, r, skin, head_box[1]) for eye in eyes]
    return {"eyes": eyes, "skin": [int(v) for v in skin], "mouth": mouth,
            "brows": brows if all(brows) else [None, None]}


def _paint(rgb: np.ndarray, where: np.ndarray, known: np.ndarray, reach: int) -> np.ndarray:
    from app.services.cutout import rig

    return rig._smear(rgb, known, where, reach)


def apply(folder: str, character: dict) -> dict:
    """Takes the kit's features off ``head.png`` in ``folder`` and adds the
    kit to ``character`` (character.json's dict), which it returns. The head
    as drawn is kept as head_drawn.png. Raises FaceError (nothing changed)
    when the eyes are not found."""
    head_path = os.path.join(folder, "head.png")
    drawn_path = os.path.join(folder, "head_drawn.png")
    shutil.copyfile(head_path, drawn_path)
    head = Image.open(drawn_path).convert("RGBA")
    kit = find(head)
    rgba = np.asarray(head).copy()
    rgb = rgba[..., :3].astype(np.float32)
    alpha = rgba[..., 3] > 127
    skin = np.array(kit["skin"], np.float32)
    r = max(e["r"] for e in kit["eyes"])

    # The pupils out of the eye whites: white inside each eye's own outline.
    for eye in kit["eyes"]:
        disk = eye.pop("_disk")
        inner = disk & ~parts._near(~disk, max(2, int(0.08 * eye["r"])))
        rgb[inner] = 255.0
    # The mouth line under the skin.
    if kit["mouth"]:
        mask = parts._near(kit["mouth"].pop("_mask"), max(2, int(0.06 * r)))
        rgb[mask] = skin
    # The brows into their own layers; the skin under them.
    if all(kit["brows"]):
        for side, brow in zip(("brow_r", "brow_l"), kit["brows"]):
            mask = parts._near(brow.pop("_mask"), 2) & alpha
            layer = np.zeros_like(rgba)
            layer[..., :3] = np.asarray(head)[..., :3]
            layer[..., 3] = np.where(mask, 255, 0)
            Image.fromarray(layer).filter(ImageFilter.SMOOTH).save(os.path.join(folder, f"{side}.png"))
            rgb[mask] = skin
            brow["image"] = f"{side}.png"
            brow["part"] = side
    rgba[..., :3] = rgb.clip(0, 255).astype(np.uint8)
    Image.fromarray(rgba).save(head_path)

    character = dict(character)
    listed = [p for p in character["parts"] if p["id"] not in ("brow_l", "brow_r")]
    head_z = next((p.get("z", 0) for p in listed if p["id"] == "head"), 2)
    if all(kit["brows"]):
        for brow in kit["brows"]:
            listed.append({"id": brow["part"], "image": brow["image"], "z": head_z + 0.5,
                           "pivot": [int(round(v)) for v in brow["c"]], "parent": "head"})
    character["parts"] = listed
    face = dict(character.get("face") or {})
    face["parent"] = "head"
    face["kit"] = kit
    character["face"] = face
    return character
