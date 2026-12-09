"""Cutting a character's picture into the parts Blender moves.

The picture is a flat cartoon of one person, front view, arms a little away
from the body, on a plain backdrop (``cutout.style.CHARACTER_POSE``). That
makes the split geometric rather than a guess:

1. **The figure** (``silhouette``): the backdrop is the colour of the border;
   what is near that colour and reaches the border is backdrop, and so are
   big enclosed pools of it (the gap between an arm and the body when a hand
   touches the hip). The rest is the figure.
2. **Three cuts** (``propose_cuts``): a line across the neck and one across
   each shoulder, from the armpit up to the outside of the shoulder. Proposed
   from the figure's outline (the narrowest row under the head; the first row
   where an arm stands apart from the body), and changed by hand when they are
   wrong. A cut is a polyline: it can follow a beard that lies over the robe,
   or the inside of a wide sleeve up to the shoulder. The cuts are what is
   saved, so a split is made again the same way.
3. **The parts** (``split``): the cuts are erased from the figure; the body is
   the piece that holds the feet, and each part is the biggest other piece
   along its cut.

Every part is a full-canvas RGBA picture of the same size, so they line up
with no alignment, the way the renderer wants them.

What a part covered of the body is filled separately (``rig``): turned, an
arm would otherwise show the hole it leaves.

No SciPy: the pieces are found with Pillow's flood fill.
"""

from __future__ import annotations

import math
from typing import Optional

import numpy as np
from PIL import Image, ImageDraw, ImageFilter

#: The parts, by the renderer's names. ``arm_l`` is the character's left
#: arm, on the right of the picture.
LIMBS = ("head", "arm_l", "arm_r")
PARTS = ("body",) + LIMBS

#: How near the backdrop's colour a pixel is to be taken for backdrop (0-255,
#: the largest channel difference). Flat cartoons keep a thick black outline
#: between the figure and the backdrop, so this can be generous.
BACKDROP_TOLERANCE = 34
#: An enclosed pool of backdrop colour this big (share of the picture) is
#: backdrop too, not a grey patch of clothing.
ENCLOSED_POOL = 0.002
#: A cut is erased this thick, and drawn on past its ends by this much, so a
#: piece is cut off even where the line meets the outline at a slant.
CUT_WIDTH = 3
CUT_OVERRUN = 6
#: A part bigger than this share of the figure was not cut off.
LARGEST_PART = 0.45


class SplitError(ValueError):
    """The picture cannot be split as asked. Says which part and why."""


def _rgb(image: Image.Image) -> np.ndarray:
    return np.asarray(image.convert("RGB")).astype(np.int16)


def _flood(mask: np.ndarray, seed: tuple[int, int]) -> np.ndarray:
    """The 4-connected piece of ``mask`` (bool) that contains ``seed`` (x, y)."""
    x, y = seed
    h, w = mask.shape
    if not (0 <= x < w and 0 <= y < h) or not mask[y, x]:
        return np.zeros_like(mask)
    canvas = Image.fromarray(mask.astype(np.uint8) * 255).copy()  # .copy(): see overlays
    ImageDraw.floodfill(canvas, (x, y), 128)
    return np.asarray(canvas) == 128


def _backdrop_colour(rgb: np.ndarray) -> np.ndarray:
    border = np.concatenate([rgb[0], rgb[-1], rgb[:, 0], rgb[:, -1]])
    return np.median(border, axis=0)


def silhouette(image: Image.Image, tolerance: int = BACKDROP_TOLERANCE) -> np.ndarray:
    """The figure, as a bool mask: everything that is not the backdrop."""
    rgb = _rgb(image)
    h, w = rgb.shape[:2]
    near = np.abs(rgb - _backdrop_colour(rgb)).max(-1) <= tolerance
    # The backdrop is what reaches the border; padded so one fill gets it all.
    padded = np.pad(near, 1, constant_values=True)
    backdrop = _flood(padded, (0, 0))[1:-1, 1:-1]
    # Enclosed pools: whatever of the rest is backdrop-coloured and big.
    rest = near & ~backdrop
    rest = np.asarray(Image.fromarray(rest.astype(np.uint8) * 255)
                      .filter(ImageFilter.MinFilter(5)).filter(ImageFilter.MaxFilter(5))) > 127
    least = ENCLOSED_POOL * h * w
    left = rest.copy()
    while left.any():
        ys, xs = np.nonzero(left)
        piece = _flood(left, (int(xs[0]), int(ys[0])))
        if piece.sum() >= least:
            backdrop |= piece & near
        left &= ~piece
    figure = ~backdrop
    # Specks of the backdrop's texture left inside the figure are the figure.
    return _fill_holes(figure, most=0.0005 * h * w)


def _fill_holes(mask: np.ndarray, most: float) -> np.ndarray:
    """Holes in ``mask`` no bigger than ``most`` pixels, filled."""
    outside = _flood(np.pad(~mask, 1, constant_values=True), (0, 0))[1:-1, 1:-1]
    holes = ~mask & ~outside
    if not holes.any():
        return mask
    filled = mask.copy()
    left = holes.copy()
    while left.any():
        ys, xs = np.nonzero(left)
        piece = _flood(left, (int(xs[0]), int(ys[0])))
        if piece.sum() <= most:
            filled |= piece
        left &= ~piece
    return filled


def _runs(row: np.ndarray) -> list[tuple[int, int]]:
    """The [start, end) runs of True in one row."""
    padded = np.concatenate([[False], row, [False]]).astype(np.int8)
    edges = np.flatnonzero(np.diff(padded))
    return list(zip(edges[::2].tolist(), edges[1::2].tolist()))


def _significant(runs: list[tuple[int, int]], least: int) -> list[tuple[int, int]]:
    return [run for run in runs if run[1] - run[0] >= least]


def propose_cuts(figure: np.ndarray) -> dict:
    """Cuts and pivots read off the figure's outline.

    Returns {"cuts": {part: [[x, y], [x, y]]}, "pivots": {part: [x, y]},
    "notes": [...]}. A part whose cut could not be found is left out and
    named in ``notes``: it is then set by hand.
    """
    h, w = figure.shape
    rows = np.flatnonzero(figure.any(axis=1))
    if not len(rows):
        raise SplitError("there is no figure in this picture: it is all backdrop")
    top, bottom = int(rows[0]), int(rows[-1])
    tall = bottom - top
    width = figure.sum(axis=1)
    cuts: dict = {}
    pivots: dict = {}
    notes: list[str] = []
    centre = float(np.nonzero(figure[top + tall // 2])[0].mean())

    # The neck: the narrowest row under the head and above the shoulders.
    # For these proportions (a big head on a short body) the head's widest
    # row is in the top quarter, and the neck within the top 40%.
    head_rows = range(top + int(0.08 * tall), top + int(0.25 * tall))
    head_widest = max(head_rows, key=lambda y: width[y])
    below = range(head_widest, top + int(0.40 * tall))
    neck = min(below, key=lambda y: (width[y], -y))
    runs = _significant(_runs(figure[neck]), 4)
    run = min(runs, key=lambda r: abs((r[0] + r[1]) / 2 - centre)) if runs else None
    if run is None:
        notes.append("head: no neck found")
    else:
        cuts["head"] = [[run[0] - 2, neck], [run[1] + 1, neck]]
        pivots["head"] = [int((run[0] + run[1]) / 2), neck]

    # The arms: the first row under the neck where the figure is three
    # pieces (an arm, the body, an arm). Its gaps are the armpits.
    least = max(4, int(0.012 * w))
    armpit = None
    # Started well under the neck: just below it, the collar and the tops of
    # the shoulders can be three pieces too. The body is the widest piece.
    for y in range((neck if run else top + tall // 4) + int(0.08 * tall), top + int(0.75 * tall)):
        pieces = _significant(_runs(figure[y]), least)
        if len(pieces) >= 3:
            widest = max(pieces, key=lambda r: r[1] - r[0])
            if any(r[1] <= widest[0] for r in pieces) and any(r[0] >= widest[1] for r in pieces):
                armpit = (y, pieces)
                break
    if armpit is None:
        notes.append("arms: no row where the arms stand apart from the body")
    else:
        y, pieces = armpit
        body = max(pieces, key=lambda r: r[1] - r[0])
        sides = {
            "arm_r": [r for r in pieces if r[1] <= body[0]],  # screen left
            "arm_l": [r for r in pieces if r[0] >= body[1]],  # screen right
        }
        for part, found in sides.items():
            if not found:
                notes.append(f"{part}: no arm on that side")
                continue
            arm = found[-1] if part == "arm_r" else found[0]
            reach = max(arm[1] - arm[0], 12)
            # The whole arm, sleeve and all: from the armpit straight up the
            # side of the body and out through the top of the shoulder. A cut
            # across the sleeve leaves half of it on the body, and the moving
            # half pulls away from it.
            # (Up the body's own edge, across the armpit's gap from the arm:
            # a thin arm leaves the figure going up from its own edge.)
            pit_x = body[0] - 1 if part == "arm_r" else body[1]
            pit = [pit_x, y]
            column = figure[:y, min(max(pit_x, 0), w - 1)][::-1]  # going up from the pit
            # Past the armpit's own gap, up through the shoulder to its top.
            inside = np.flatnonzero(column)
            start = int(inside[0]) if len(inside) else 0
            out_of = np.flatnonzero(~column[start:])
            shoulder_y = y - (start + int(out_of[0])) if len(out_of) else top
            out = [pit_x, max(0, shoulder_y - 4)]
            cuts[part] = [pit, out]
            # The joint: in the shoulder, a little out from the cut, a third
            # of the way down from its top.
            outward = -1 if part == "arm_r" else 1
            pivots[part] = [int(pit_x + outward * 0.15 * reach),
                            int(shoulder_y + (y - shoulder_y) / 3)]

    feet = np.flatnonzero(figure[bottom])
    pivots["body"] = [int(feet.mean()) if len(feet) else int(centre), bottom]
    return {"cuts": cuts, "pivots": pivots, "notes": notes}


def clean_line(line) -> list[list[int]]:
    """A cut as stored: two or more [x, y] points, whole pixels."""
    points = [[int(round(float(p[0]))), int(round(float(p[1])))] for p in line or []]
    if len(points) < 2:
        raise SplitError("a cut needs two points at least")
    return points


def _cut_line(shape: tuple[int, int], line) -> np.ndarray:
    """The cut (a polyline) as a bool mask, drawn on past both ends."""
    points = [tuple(map(float, p)) for p in clean_line(line)]

    def past(a, b):
        length = math.hypot(b[0] - a[0], b[1] - a[1]) or 1.0
        return (b[0] + (b[0] - a[0]) / length * CUT_OVERRUN,
                b[1] + (b[1] - a[1]) / length * CUT_OVERRUN)

    drawn = [past(points[1], points[0])] + points + [past(points[-2], points[-1])]
    canvas = Image.new("L", (shape[1], shape[0]), 0)
    ImageDraw.Draw(canvas).line(drawn, fill=255, width=CUT_WIDTH, joint="curve")
    return np.asarray(canvas) > 127


def _near(mask: np.ndarray, reach: int) -> np.ndarray:
    return np.asarray(Image.fromarray(mask.astype(np.uint8) * 255)
                      .filter(ImageFilter.MaxFilter(2 * reach + 1))) > 127


def _feet(figure: np.ndarray, pivot=None) -> tuple[int, int]:
    """A pixel of the figure at the feet: the body is the piece holding it."""
    h, w = figure.shape
    if pivot is not None:
        x, y = int(pivot[0]), int(pivot[1])
        for dy in range(0, 40):
            if 0 <= y - dy < h and 0 <= x < w and figure[y - dy, x]:
                return x, y - dy
    ys, xs = np.nonzero(figure)
    lowest = ys.max()
    row = xs[ys >= lowest - 8]
    x = int(np.median(row))
    for y in range(int(lowest), int(lowest) - 200, -1):
        if figure[y, x]:
            return x, y
    return int(xs[ys.argmax()]), int(lowest)


def split(image: Image.Image, figure: np.ndarray, cuts: dict,
          feet: Optional[list] = None) -> dict[str, np.ndarray]:
    """The masks of every part (bool, full canvas), from the figure and the cuts.

    The body is the piece that holds the feet once the cuts are erased; each
    part is the biggest other piece along its cut. Raises SplitError naming a
    cut that does not cut its part off."""
    h, w = figure.shape
    total = int(figure.sum())
    lines = {part: _cut_line((h, w), line) for part, line in cuts.items() if part in LIMBS}
    every_cut = np.zeros_like(figure)
    for line in lines.values():
        every_cut |= line
    apart = figure & ~every_cut
    body = _flood(apart, _feet(apart, feet))
    if body.sum() < (1 - LARGEST_PART) * total * 0.5:
        raise SplitError("the cuts leave too little of the body: check that no cut "
                         "crosses the body itself")
    masks: dict[str, np.ndarray] = {}
    for part, line_mask in lines.items():
        left = apart & ~body & _near(line_mask, 3)
        for other in masks.values():
            left &= ~other
        best = np.zeros_like(figure)
        while left.any():
            ys, xs = np.nonzero(left)
            piece = _flood(apart & ~body, (int(xs[0]), int(ys[0])))
            if piece.sum() > best.sum():
                best = piece
            left &= ~piece
        piece = best
        if not piece.any():
            raise SplitError(
                f"{part}: its cut does not cut it off from the body; draw the cut "
                "across the figure from outline to outline, around anything that "
                "lies over the body (a beard, a wide sleeve)")
        if piece.sum() > LARGEST_PART * total:
            raise SplitError(
                f"{part}: the piece its cut makes is {100 * piece.sum() / total:.0f}% "
                "of the figure, more than a part can be")
        # The cut's own pixels go to the part on its side.
        grown = np.asarray(Image.fromarray(piece.astype(np.uint8) * 255)
                           .filter(ImageFilter.MaxFilter(CUT_WIDTH + 2))) > 127
        masks[part] = piece | (grown & line_mask & figure)
    taken = np.zeros_like(figure)
    for mask in masks.values():
        taken |= mask
    masks["body"] = body | (figure & ~taken & ~apart)  # the cuts' pixels on the body's side
    # Loose pieces (a curl of hair drawn apart from the head, a speck) go with
    # the nearest part, or a turned head leaves them hanging in the air.
    loose = figure & ~taken & ~masks["body"]
    reach = max(8, int(0.03 * w))
    while loose.any():
        ys, xs = np.nonzero(loose)
        piece = _flood(loose, (int(xs[0]), int(ys[0])))
        loose &= ~piece
        around = _near(piece, reach)
        owner = max(masks, key=lambda part: int((masks[part] & around).sum()))
        masks[owner] = masks[owner] | piece
    return masks


def layer(image: Image.Image, mask: np.ndarray, feather: float = 0.6) -> Image.Image:
    """A full-canvas RGBA part: the picture's pixels where ``mask`` is."""
    alpha = Image.fromarray(mask.astype(np.uint8) * 255)
    if feather:
        alpha = alpha.filter(ImageFilter.GaussianBlur(feather))
    out = image.convert("RGBA").copy()
    out.putalpha(alpha)
    return out


def preview(image: Image.Image, masks: dict[str, np.ndarray], rig: dict) -> Image.Image:
    """The picture with each part tinted, its cut drawn and its pivot marked."""
    tints = {"body": (90, 160, 255), "head": (255, 190, 40),
             "arm_l": (80, 220, 120), "arm_r": (240, 90, 200)}
    base = np.asarray(image.convert("RGB")).astype(np.float32)
    shown = base * 0.35 + 255 * 0.65  # washed out, so the tints read
    for part, mask in masks.items():
        tint = np.array(tints.get(part, (200, 200, 200)), np.float32)
        shown[mask] = base[mask] * 0.55 + tint * 0.45
    out = Image.fromarray(shown.clip(0, 255).astype(np.uint8))
    draw = ImageDraw.Draw(out)
    for part, line in (rig.get("cuts") or {}).items():
        draw.line([tuple(point) for point in line], fill=(220, 30, 30), width=4, joint="curve")
    for part, (x, y) in (rig.get("pivots") or {}).items():
        draw.ellipse([x - 9, y - 9, x + 9, y + 9], outline=(0, 0, 0), width=3,
                     fill=tints.get(part, (255, 255, 255)))
    return out
