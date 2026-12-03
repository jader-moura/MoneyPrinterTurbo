"""Camera moves on a scene: push in on a face, pull out to reveal, pan from
one thing to another.

Why
---
A picture could move in one of seven fixed ways (zoom, pan left, and so on),
all of them about the middle of the frame, and an animated clip could not be
moved at all. An editor lets you say *where*: push in on the face, on the
letter in his hand, on the window that matters. This is that, with a set of
moves to choose from.

How
---
The move is not baked into the scene's clip. It is kept on the scene
(``camera``) and applied when the video is rendered, to the frames of
whatever the scene shows, so it is the same for a still picture and for an
animated clip. The editor's preview draws the same move with the same
numbers (``editor-camera.js`` mirrors :func:`window`).

A still picture already drifts on its own (the image motion baked into its
clip). With a camera move it would move twice, so the editor bakes that scene
as a still when a move is put on it.

The numbers
-----------
:func:`window` says, for a moment of the scene, how far the frame is zoomed
(1 = the whole picture) and where the zoomed window sits (0 = against the
left or top edge, 1 = against the right or bottom), which is what
``video_effects.move_still_frame`` takes.

A zoom is *about* the chosen point: that point stays where it is on the
screen and everything else grows away from it. It is not slid to the middle
of the frame. That was tried first ("centre the window on the point as far
as the edges allow") and it shook: the window can only be centred once the
zoom has left room for it, so a slide towards the point was mixed into every
zoom, at a speed that had nothing to do with the zoom's own easing. A
punch-in aimed a little below the middle jumped a hundred pixels in its
first frame.
"""

from __future__ import annotations

import math
from typing import Any, Optional, Tuple

#: ``name: (label, what it does, whether it goes from one point to another)``.
#: The order is the order the editor lists them in.
MOVES = {
    "push_in": ("Push in", "Moves slowly in on the point, for the whole scene.", False),
    "punch_in": ("Punch in", "Jumps in on the point at the start and holds.", False),
    "pull_out": ("Pull out", "Starts close on the point and opens to the whole picture.", False),
    "pan": ("Pan", "Travels from the first point to the second.", True),
    "drift": ("Handheld drift", "Stays near the point, wandering a little.", False),
    "hold_snap": ("Hold, then snap", "Still until the end, then snaps in on the point.", False),
}
#: How far a move zooms: the least, the most, and what it is when not said.
AMOUNTS = (0.08, 0.8)
DEFAULT_AMOUNT = 0.3
#: Seconds a punch-in takes to land, and a snap at the end.
_PUNCH_SECONDS = 0.35
_SNAP_SECONDS = 0.45
#: How close a pan and a drift stay: the frame is zoomed at least this much,
#: or there is nowhere to travel to.
_PAN_ZOOM = 1.18
_DRIFT_ZOOM = 1.1


class CameraError(ValueError):
    """This camera move cannot be made. Says what is wrong with it."""


def _unit(value: float) -> float:
    return min(1.0, max(0.0, float(value)))


def _ease(progress: float) -> float:
    """Slow out, slow in: a move that starts and stops, not one that jerks."""
    progress = _unit(progress)
    return progress * progress * (3.0 - 2.0 * progress)


def _ease_out(progress: float) -> float:
    """Fast, then settling: how a punch-in lands."""
    progress = _unit(progress)
    return 1.0 - (1.0 - progress) ** 3


def checked(value: Any) -> Optional[dict]:
    """A camera move as it is kept on a scene, or ``None`` for none.

    ``{"move", "x", "y", "amount"}`` and, for a move between two points,
    ``"x2"`` and ``"y2"``. Points are fractions of the frame from its top
    left corner.
    """
    if not isinstance(value, dict) or not str(value.get("move") or "").strip():
        return None
    move = str(value["move"]).strip().lower()
    if move not in MOVES:
        raise CameraError(
            f"{move!r} is not a camera move; it is one of {', '.join(MOVES)}")

    def number(key: str, default: float, low: float, high: float) -> float:
        raw = value.get(key)
        if raw in (None, ""):
            return default
        try:
            found = float(raw)
        except (TypeError, ValueError):
            raise CameraError(f"the camera move's {key} must be a number") from None
        if not math.isfinite(found) or not low <= found <= high:
            raise CameraError(
                f"the camera move's {key} is {found:g}; it is between {low:g} and {high:g}")
        return round(found, 4)

    found = {
        "move": move,
        "x": number("x", 0.5, 0.0, 1.0),
        "y": number("y", 0.5, 0.0, 1.0),
        "amount": number("amount", DEFAULT_AMOUNT, AMOUNTS[0], AMOUNTS[1]),
    }
    if MOVES[move][2]:
        found["x2"] = number("x2", found["x"], 0.0, 1.0)
        found["y2"] = number("y2", found["y"], 0.0, 1.0)
    # What the picture's own motion was before the move switched it off, so
    # that taking the move away can put it back. The editor writes it.
    if "baked" in value:
        found["baked"] = str(value.get("baked") or "")
    return found


#: Counted up when the same camera move starts to give a different picture,
#: so that a clip rendered the old way is not taken for the new one.
REVISION = 2


def _placed(point: float, scale: float) -> float:
    """Where the zoomed window sits so that ``point`` stays where it is on
    the screen: the same share of the way across the room the zoom leaves
    as the point is across the picture. It does not depend on the zoom,
    which is what keeps a zoom about a point from sliding."""
    return _unit(point)


def window(camera: dict, at: float, seconds: float) -> Tuple[float, float, float]:
    """``(scale, focus_x, focus_y)`` at ``at`` seconds into a scene that is
    ``seconds`` long. Past its end the move stays where it finished."""
    seconds = max(float(seconds), 1e-3)
    at = max(0.0, float(at))
    progress = _unit(at / seconds)
    move = camera["move"]
    amount = float(camera.get("amount", DEFAULT_AMOUNT))
    x, y = float(camera.get("x", 0.5)), float(camera.get("y", 0.5))

    if move == "push_in":
        scale = 1.0 + amount * _ease(progress)
    elif move == "punch_in":
        scale = 1.0 + amount * _ease_out(at / min(_PUNCH_SECONDS, seconds))
    elif move == "pull_out":
        scale = 1.0 + amount * (1.0 - _ease(progress))
    elif move == "hold_snap":
        snap = min(_SNAP_SECONDS, seconds)
        scale = 1.0 + amount * _ease_out((at - (seconds - snap)) / snap)
    elif move == "pan":
        # The window goes from one point to the other, eased, at one zoom.
        scale = max(_PAN_ZOOM, 1.0 + amount)
        along = _ease(progress)
        start = (_placed(x, scale), _placed(y, scale))
        end = (_placed(float(camera.get("x2", x)), scale),
               _placed(float(camera.get("y2", y)), scale))
        return (scale, start[0] + (end[0] - start[0]) * along,
                start[1] + (end[1] - start[1]) * along)
    else:  # drift
        scale = max(_DRIFT_ZOOM, 1.0 + amount * 0.5)
        # A few slow waves that never line up: a hand, not a machine.
        # Small and slow: it should be felt, not watched.
        reach = 0.018
        x += reach * (0.6 * math.sin(at * 1.1) + 0.4 * math.sin(at * 1.9 + 1.3))
        y += reach * (0.6 * math.sin(at * 0.9 + 0.7) + 0.4 * math.sin(at * 1.5 + 2.1))
        scale *= 1.0 + 0.006 * math.sin(at * 0.6 + 0.4)
    return scale, _placed(x, scale), _placed(y, scale)


def applied(clip, camera: dict, seconds: float):
    """``clip`` with the camera move on it: every frame is the window the
    move has reached, drawn at the clip's own size."""
    import numpy as np

    from app.services.utils import video_effects

    def moved(get_frame, at: float):
        scale, focus_x, focus_y = window(camera, at, seconds)
        frame = get_frame(at)
        if scale <= 1.0005:
            return frame
        sampled = video_effects.move_still_frame(frame, scale, focus_x, focus_y)
        # A mask is floats: the resampling overshoots a hard edge.
        if sampled.ndim == 2:
            return np.clip(sampled, 0.0, 1.0)
        return sampled

    return clip.transform(moved, apply_to=["mask"])
