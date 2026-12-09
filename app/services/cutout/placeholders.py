"""Stand-in art, so the renderer can be checked before any picture is generated.

It imitates what the real steps produce:

* a character as full-canvas RGBA layers of one size (what Qwen-Image-Layered
  gives), with its ``character.json``;
* a copy of the head with the eyes closed, moved by a pixel or two and noisy
  (what Qwen-Image-Edit gives), turned into an overlay by ``overlays.extract``;
* a background in two layers, far and near, for parallax.

Adapted from the cutout-animator reference ``make_test_assets.py``.
"""

from __future__ import annotations

import json
import os

import numpy as np
from PIL import Image, ImageDraw

from app.services.cutout import overlays

W, H = 1024, 1536
INK = (25, 20, 20, 255)
LW = 12
SKIN = (205, 150, 105, 255)


def _canvas() -> Image.Image:
    return Image.new("RGBA", (W, H), (0, 0, 0, 0))


def _body(robe=(178, 74, 52, 255)) -> Image.Image:
    im = _canvas()
    d = ImageDraw.Draw(im)
    d.polygon([(380, 600), (644, 600), (760, 1500), (264, 1500)], fill=robe, outline=INK, width=LW)
    d.polygon([(470, 600), (554, 600), (590, 1500), (434, 1500)], fill=(225, 215, 190, 255),
              outline=INK, width=LW)
    d.rectangle([300, 1060, 724, 1110], fill=(120, 70, 40, 255), outline=INK, width=LW)  # belt
    return im


def _arm(side: str, sleeve=(160, 64, 45, 255)) -> Image.Image:
    im = _canvas()
    d = ImageDraw.Draw(im)
    x = 300 if side == "r" else 634  # the character's right is the screen's left
    d.rounded_rectangle([x, 610, x + 90, 1060], radius=40, fill=sleeve, outline=INK, width=LW)
    d.ellipse([x - 5, 1030, x + 95, 1130], fill=SKIN, outline=INK, width=LW)
    return im


def _head(eyes_closed: bool = False, cloth=(236, 232, 214, 255), band=(170, 50, 50, 255)) -> Image.Image:
    im = _canvas()
    d = ImageDraw.Draw(im)
    d.ellipse([352, 230, 672, 600], fill=SKIN, outline=INK, width=LW)  # face
    d.chord([340, 150, 684, 470], 180, 360, fill=cloth, outline=INK, width=LW)  # head cloth
    d.rectangle([340, 300, 684, 330], fill=band, outline=INK, width=8)
    d.chord([380, 440, 644, 690], 0, 180, fill=(70, 50, 40, 255), outline=INK, width=LW)  # beard
    for cx in (450, 574):
        if eyes_closed:
            d.arc([cx - 38, 370, cx + 38, 430], 10, 170, fill=INK, width=LW)
        else:
            d.ellipse([cx - 38, 360, cx + 38, 450], fill=(255, 255, 255, 255), outline=INK, width=LW)
            d.ellipse([cx - 12, 395, cx + 14, 425], fill=INK)
    d.line([(512, 420), (490, 480), (520, 485)], fill=INK, width=10)  # nose
    d.arc([472, 510, 552, 550], 20, 160, fill=INK, width=10)  # mouth, closed
    return im


def _editlike(im: Image.Image, rng: np.random.Generator, dy: int, dx: int) -> Image.Image:
    """What an edit model does to a picture: a small shift, a little noise."""
    a = np.asarray(im).astype(np.int16)
    a = np.roll(a, (dy, dx), axis=(0, 1))
    noise = rng.integers(-3, 4, a.shape[:2] + (3,))
    a[..., :3] = np.clip(a[..., :3] + noise * (a[..., 3:4] > 0), 0, 255)
    return Image.fromarray(a.astype(np.uint8))


def character(folder: str, *, robe=(178, 74, 52, 255), cloth=(236, 232, 214, 255),
              seed: int = 3) -> str:
    """A placeholder character in ``folder``, with its blink overlay. Returns ``folder``."""
    raw = os.path.join(folder, "raw")
    os.makedirs(raw, exist_ok=True)
    _body(robe).save(os.path.join(folder, "body.png"))
    _arm("r").save(os.path.join(folder, "arm_r.png"))
    _arm("l").save(os.path.join(folder, "arm_l.png"))
    _head(cloth=cloth).save(os.path.join(folder, "head.png"))
    closed = os.path.join(raw, "head_eyes_closed.png")
    _editlike(_head(eyes_closed=True, cloth=cloth), np.random.default_rng(seed), 2, -1).save(closed)
    report = overlays.extract(os.path.join(folder, "head.png"), os.path.join(folder, "overlays"),
                              {"eyes": {"closed": closed}})
    rig = {
        "name": os.path.basename(folder.rstrip("/\\")),
        "canvas": [W, H],
        "parts": [
            {"id": "body", "image": "body.png", "z": 0, "pivot": [512, 1500]},
            {"id": "arm_r", "image": "arm_r.png", "z": 1, "parent": "body", "pivot": [345, 640]},
            {"id": "head", "image": "head.png", "z": 2, "parent": "body", "pivot": [512, 600]},
            {"id": "arm_l", "image": "arm_l.png", "z": 3, "parent": "body", "pivot": [679, 640]},
        ],
        "face": {"parent": "head", "eyes_closed": "overlays/eyes_closed.png"},
        "breathe_part": "body",
        "talk_part": "head",
        "placeholder": True,
        "overlays_ok": report["ok"],
    }
    with open(os.path.join(folder, "character.json"), "w", encoding="utf-8") as f:
        json.dump(rig, f, indent=2)
    return folder


def background(folder: str, name: str = "village") -> tuple[str, str]:
    """A far layer (houses, ground) and a near one (a bush, a rock). Returns both paths."""
    os.makedirs(folder, exist_ok=True)
    bw, bh = 2400, 1350
    far = Image.new("RGBA", (bw, bh), (214, 190, 150, 255))
    d = ImageDraw.Draw(far)
    for i, x in enumerate(range(-100, bw, 420)):  # houses
        top = 520 + (i % 3) * 60
        d.rectangle([x, top, x + 360, 1100], fill=(198, 160, 110, 255), outline=INK, width=10)
        d.rectangle([x + 140, top + 180, x + 220, top + 300], fill=(90, 60, 40, 255), outline=INK, width=8)
    d.rectangle([0, 1000, bw, bh], fill=(120, 150, 70, 255), outline=INK, width=10)
    near = Image.new("RGBA", (bw, bh), (0, 0, 0, 0))
    d = ImageDraw.Draw(near)
    d.ellipse([-200, 900, 500, 1600], fill=(70, 120, 60, 255), outline=INK, width=12)  # bush
    d.rounded_rectangle([1950, 950, 2450, 1500], radius=60, fill=(150, 140, 125, 255), outline=INK, width=12)
    far_path = os.path.join(folder, f"{name}_far.png")
    near_path = os.path.join(folder, f"{name}_near.png")
    far.save(far_path)
    near.save(near_path)
    return far_path, near_path
