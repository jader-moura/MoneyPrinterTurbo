"""Blinks: the member's eyes closed, as an overlay laid on the head.

1. The whole picture goes to the image server's edit model: "close the eyes,
   keep everything else". The whole picture rather than the head alone: the
   model draws the face it sees in its body and style.
2. The edit is moved back onto the original (``rig.aligned``) and given the
   head's shape (the head layer's alpha), so it is a copy of the head layer
   with the eyes closed.
3. ``overlays.extract`` keeps only what changed (the eyes), corrected for the
   edit model's small shift, feathered: ``overlays/eyes_closed.png``. The
   renderer shows it for two frames every few seconds.

An edit that changed more than the eyes (``overlays.MAX_CHANGE`` of the head)
is reported, to be drawn again. ``blink_preview.png`` shows the head open and
closed, side by side.
"""

from __future__ import annotations

import io
import os

import numpy as np
from loguru import logger
from PIL import Image, ImageFilter

from app.services import cast
from app.services.cutout import overlays, rig

INSTRUCTION = (
    "Change Picture 1: close this person's eyes, as in a blink: the eyelids"
    " shut, each eye a single curved black line. Keep everything else exactly"
    " as it is: the same face, eyebrows, mouth, hair, clothes, colours, black"
    " outlines, style, position, framing and background."
)
PREVIEW = "blink_preview.png"


def make(task_id: str, member_id: str) -> dict:
    """Draws the closed eyes and writes the overlay. Slow: the queue runs it.
    Returns the overlay report."""
    member = rig._member(task_id, member_id)
    out = rig.folder(task_id, member["id"])
    head_path = os.path.join(out, "head.png")
    if not os.path.isfile(head_path):
        raise rig.RigError(f"rig {member['name']} first: the blink is laid on the head")
    with open(cast.picture_path(task_id, member["file"]), "rb") as handle:
        data = handle.read()
    logger.info(f"drawing {member['name']} with closed eyes ({task_id})")
    edited = Image.open(io.BytesIO(rig.edit_picture(data, INSTRUCTION))).convert("RGB")
    original = Image.open(io.BytesIO(data)).convert("RGB")
    closed = rig.aligned(original, edited).convert("RGBA")
    head = Image.open(head_path).convert("RGBA")
    closed.putalpha(head.getchannel("A"))
    raw = os.path.join(out, "raw")
    os.makedirs(raw, exist_ok=True)
    variant = os.path.join(raw, "head_eyes_closed.png")
    closed.save(variant)
    # Inside the head, away from its outline (see ``overlays.extract``).
    inset = max(8, int(0.025 * head.width)) | 1
    inner = np.asarray(head.getchannel("A").point(lambda a: 255 if a > 127 else 0)
                       .filter(ImageFilter.MinFilter(inset))) > 127
    report = overlays.extract(head_path, os.path.join(out, "overlays"),
                              {"eyes": {"closed": variant}}, region=inner,
                              specks=max(5, int(0.012 * head.width)))
    _preview(head, Image.open(os.path.join(out, "overlays", "eyes_closed.png")).convert("RGBA"),
             os.path.join(out, PREVIEW))
    rig.build(task_id, member["id"])  # character.json now names the overlay
    info = report["groups"]["eyes"]["variants"]["closed"]
    state = rig._read(task_id, member["id"]) or {}
    state["blink"] = {"ok": report["ok"], "changed": info["changed_fraction"],
                      "shift": info["shift"], "bbox": report["groups"]["eyes"]["bbox"]}
    rig._write(task_id, member["id"], state)
    if not report["ok"]:
        raise rig.RigError(
            f"the edit changed more than {member['name']}'s eyes "
            f"({info['changed_fraction']:.0%} of the picture); draw the blink again")
    return report


def _preview(head: Image.Image, overlay: Image.Image, path: str) -> None:
    """The head with its eyes open and closed, cropped to the head, side by side."""
    alpha = np.asarray(head.getchannel("A"))
    ys, xs = np.nonzero(alpha > 0)
    if not len(xs):
        return
    box = (int(xs.min()), int(ys.min()), int(xs.max()) + 1, int(ys.max()) + 1)
    backdrop = Image.new("RGBA", head.size, (238, 230, 214, 255))
    opened = Image.alpha_composite(backdrop, head).crop(box)
    shut = Image.alpha_composite(Image.alpha_composite(backdrop, head), overlay).crop(box)
    sheet = Image.new("RGB", (opened.width * 2 + 12, opened.height), (255, 255, 255))
    sheet.paste(opened.convert("RGB"), (0, 0))
    sheet.paste(shut.convert("RGB"), (opened.width + 12, 0))
    sheet.save(path)


def described(task_id: str, member_id: str, endpoint: str = "") -> dict:
    state = rig._read(task_id, member_id) or {}
    return {"blink": state.get("blink"),
            "blink_preview": rig.file_url(task_id, member_id, PREVIEW, endpoint)}
