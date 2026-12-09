"""Overlay layers (closed eyes, later mouths and brows) from edited copies of a head.

An edit model ("keep everything identical, only close the eyes") redraws the
whole picture: it moves it by a pixel or two and adds noise everywhere. Showing
that whole redrawn head over the original for a blink would make the head
shimmer. So, for each group of variants:

1. each variant is moved back onto the base (phase correlation, whole pixels);
2. the pixels that really changed are found, and specks are dropped;
3. one mask is shared by the group (every mouth covers the same area, so a
   small mouth always hides the base mouth under it), grown, its holes filled
   and its edge feathered;
4. each overlay is a full-canvas RGBA picture holding only that region.

A variant that changed more than ``MAX_CHANGE`` of the picture is reported:
the edit altered more than the feature, so it should be drawn again.

Adapted from the cutout-animator reference ``extract_overlays.py``, without
SciPy: specks go by a morphological opening, holes by a flood fill from the
border.
"""

from __future__ import annotations

import json
import os
from typing import Mapping

import numpy as np
from PIL import Image, ImageDraw, ImageFilter

#: More than this share of the picture changed: the edit went beyond the feature.
MAX_CHANGE = 0.15


def load(path: str) -> np.ndarray:
    return np.asarray(Image.open(path).convert("RGBA")).astype(np.float32) / 255.0


def estimate_shift(a: np.ndarray, b: np.ndarray) -> tuple[int, int]:
    """The whole-pixel (dy, dx) that best moves ``b`` onto ``a``."""
    ga = a[..., :3].mean(-1) * a[..., 3]
    gb = b[..., :3].mean(-1) * b[..., 3]
    r = np.fft.fft2(ga) * np.conj(np.fft.fft2(gb))
    r /= np.abs(r) + 1e-9
    corr = np.fft.ifft2(r).real
    dy, dx = np.unravel_index(np.argmax(corr), corr.shape)
    h, w = corr.shape
    if dy > h // 2:
        dy -= h
    if dx > w // 2:
        dx -= w
    return int(dy), int(dx)


def shift(img: np.ndarray, dy: int, dx: int) -> np.ndarray:
    out = np.zeros_like(img)
    h, w = img.shape[:2]
    ys, yd = (slice(0, h - dy), slice(dy, h)) if dy >= 0 else (slice(-dy, h), slice(0, h + dy))
    xs, xd = (slice(0, w - dx), slice(dx, w)) if dx >= 0 else (slice(-dx, w), slice(0, w + dx))
    out[yd, xd] = img[ys, xs]
    return out


def changed_mask(base: np.ndarray, var: np.ndarray, thresh: float) -> np.ndarray:
    diff = np.abs(base - var)
    d = np.maximum(diff[..., :3].max(-1) * np.maximum(base[..., 3], var[..., 3]), diff[..., 3])
    return d > thresh


def _mask_image(mask: np.ndarray) -> Image.Image:
    return Image.fromarray((mask * 255).astype(np.uint8))


def drop_specks(mask: np.ndarray, size: int = 3) -> np.ndarray:
    """An opening: anything thinner than ``size`` pixels goes, shapes stay."""
    img = _mask_image(mask).filter(ImageFilter.MinFilter(size)).filter(ImageFilter.MaxFilter(size))
    return np.asarray(img) > 127


def fill_holes(mask: np.ndarray) -> np.ndarray:
    """Fill what the mask encloses (the inside of an open mouth that matches the base)."""
    # .copy(): an image made by fromarray shares the array read-only, and
    # Pillow 13 then ignores the fill without a word.
    padded = Image.fromarray(np.pad(mask, 1).astype(np.uint8) * 255).copy()
    ImageDraw.floodfill(padded, (0, 0), 128)
    outside = np.asarray(padded)[1:-1, 1:-1] == 128
    return ~outside


def extract(base_path: str, out_dir: str, groups: Mapping[str, Mapping[str, str]], *,
            thresh: float = 0.12, grow: int = 9, feather: float = 1.5,
            max_shift: int = 24, region=None, specks: int = 3) -> dict:
    """Write ``<group>_<key>.png`` overlays and ``overlays_report.json`` to ``out_dir``.

    ``groups`` is {"eyes": {"closed": "head_eyes_closed.png"}, ...}. Returns the
    report; its ``ok`` is False when a variant changed too much. ``region`` (a
    bool mask) limits what counts as changed: an edit model redraws a head's
    outline a little differently, and that edge, shown for a blink, is a
    fringe around the head. ``specks``: changes thinner than this many pixels
    are dropped; a closed eye is a solid change, a redrawn curl of hair a
    thin one.
    """
    os.makedirs(out_dir, exist_ok=True)
    base = load(base_path)
    h, w = base.shape[:2]
    report: dict = {"base": base_path, "groups": {}, "ok": True}

    for name, pairs in groups.items():
        variants, info = {}, {}
        union = np.zeros((h, w), bool)
        for key, path in pairs.items():
            v = load(path)
            if v.shape != base.shape:
                resized = Image.open(path).convert("RGBA").resize((w, h), Image.LANCZOS)
                v = np.asarray(resized).astype(np.float32) / 255
            dy, dx = estimate_shift(base, v)
            if abs(dy) > max_shift or abs(dx) > max_shift:
                dy = dx = 0
            v = shift(v, dy, dx)
            m = changed_mask(base, v, thresh)
            if region is not None:
                m &= region
            m = drop_specks(m, specks | 1)
            frac = float(m.mean())
            info[key] = {"shift": [dy, dx], "changed_fraction": round(frac, 4)}
            if frac > MAX_CHANGE:
                info[key]["warning"] = "large change: the edit altered more than this feature"
                report["ok"] = False
            variants[key] = v
            union |= m

        mask_img = _mask_image(union)
        if grow > 1:
            mask_img = mask_img.filter(ImageFilter.MaxFilter(grow | 1))
        mask_img = _mask_image(fill_holes(np.asarray(mask_img) > 127))
        if feather:
            mask_img = mask_img.filter(ImageFilter.GaussianBlur(feather))
        mask = np.asarray(mask_img).astype(np.float32) / 255.0

        ys, xs = np.nonzero(mask > 0.5)
        bbox = [int(xs.min()), int(ys.min()), int(xs.max()), int(ys.max())] if len(xs) else None
        for key, v in variants.items():
            out = v.copy()
            # Inside the mask the variant; where it is transparent, the base.
            out[..., :3] = np.where(v[..., 3:4] > 0.01, v[..., :3], base[..., :3])
            out[..., 3] = mask * np.maximum(v[..., 3], base[..., 3])
            fn = os.path.join(out_dir, f"{name}_{key}.png")
            Image.fromarray((out * 255).round().astype(np.uint8)).save(fn)
            info[key]["file"] = fn
        report["groups"][name] = {"bbox": bbox, "variants": info}

    with open(os.path.join(out_dir, "overlays_report.json"), "w", encoding="utf-8") as f:
        json.dump(report, f, indent=2)
    return report
