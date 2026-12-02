"""Effects on a moment of the picture: a flash on the reveal, a shake on the
impact, a glitch, a stretch in black and white.

Why
---
The picture had one look for the whole video (the Finish look). Nothing could
be done to one moment of it: the flash that goes with a camera shutter, the
shake that goes with a boom, the black and white of a memory. An editor's
worth is in what its menus hold, so this is a catalogue (:data:`EFFECTS`).

How
---
An effect is a piece of the direction made by hand (``direction.json``, kind
``"fx"``), tied to the spoken words like the rest, and lasting from one
moment to another. It is carried out in the finishing pass, as ffmpeg filters
that are switched on for that stretch of the video only, so it costs nothing
where it is not, and it is over whatever the scenes show (a picture, an
animated clip, a map). The captions and cards are drawn after it and are not
touched.

Two of them move the frame (the shake and the zoom punch). Those are one
``zoompan`` over the whole video, whose zoom and offset are zero outside the
effects' moments; it is only added when there is one.

The editor's preview draws each with CSS from the same numbers
(``editor-fx.js``): close, not exact.
"""

from __future__ import annotations

import math
from typing import List, Sequence, Tuple

#: ``name: (label, group, seconds it lasts when first put, what it is)``.
#: The order is the order the editor lists them in.
EFFECTS = {
    "flash": ("Flash", "Moments", 0.45, "A white flash that fades: a camera, a reveal."),
    "dip": ("Blink to black", "Moments", 0.5, "The picture goes dark and comes back."),
    "shake": ("Shake", "Moments", 0.6, "The frame shakes and settles: an impact."),
    "punch": ("Zoom punch", "Moments", 0.4, "A quick jolt in and back: emphasis on a word."),
    "glitch": ("Glitch", "Moments", 0.5, "Colours split and jump, as a broken signal does."),
    "bw": ("Black and white", "Stretches", 4.0, "No colour: a memory, an old record."),
    "blur": ("Blur", "Stretches", 3.0, "Out of focus: something not yet known."),
    "vhs": ("Old tape", "Stretches", 4.0, "Colour fringes and noise, as on a worn tape."),
    "grain": ("Heavy grain", "Stretches", 4.0, "Coarse film grain."),
    "vignette": ("Dark edges", "Stretches", 4.0, "The edges fall off to black: closing in."),
    "negative": ("Negative", "Stretches", 1.5, "Light and dark swapped: an X-ray, a shock."),
}
#: How much weaker or stronger than usual one may be.
STRENGTHS = (0.5, 1.5)
SHORTEST, LONGEST = 0.15, 60.0
#: The two that move the frame.
_MOVING = ("shake", "punch")
#: How far the frame is zoomed while it shakes, so that its edges stay hidden.
_SHAKE_ZOOM = 0.07
_PUNCH_ZOOM = 0.12


class EffectError(ValueError):
    """There is no such effect. Says which there are."""


def known(name) -> str:
    name = str(name or "").strip().lower()
    if name not in EFFECTS:
        raise EffectError(
            f"{name!r} is not an effect; it is one of {', '.join(EFFECTS)}"
            if name else "choose the effect from the list")
    return name


def strength_of(value) -> float:
    try:
        strength = float(value)
    except (TypeError, ValueError):
        return 1.0
    if not math.isfinite(strength):
        return 1.0
    return min(STRENGTHS[1], max(STRENGTHS[0], strength))


def _on(start: float, end: float, clock: str = "t") -> str:
    return f"between({clock},{start:.3f},{end:.3f})"


def _along(start: float, end: float, clock: str = "t") -> str:
    """0 at the start of the effect, 1 at its end."""
    return f"(({clock}-{start:.3f})/{max(end - start, 0.001):.3f})"


def colour_filters(effects: Sequence[Tuple[float, float, str, float]],
                   width: int) -> List[str]:
    """The filters of every effect that changes how the picture looks, each
    switched on for its own stretch."""
    chain: List[str] = []
    scale = max(float(width), 1.0) / 1080.0
    for start, end, name, strength in sorted(effects):
        if end <= start or name in _MOVING:
            continue
        on = f"enable='{_on(start, end)}'"
        along = _along(start, end)
        if name == "flash":
            chain.append(
                f"eq=brightness='{0.6 * strength:.3f}*(1-{along})':"
                f"saturation='1-0.5*(1-{along})':eval=frame:{on}")
        elif name == "dip":
            chain.append(
                f"eq=brightness='-{min(1.0, 0.85 * strength):.3f}*sin(PI*{along})':"
                f"eval=frame:{on}")
        elif name == "glitch":
            # A few slices, each split a different way: it jumps, it is not a tint.
            pattern = (1.0, -0.6, 0.35, -1.0, 0.7)
            slices = max(3, min(len(pattern), int(round((end - start) / 0.1))))
            step = (end - start) / slices
            for at in range(slices):
                shift = int(round(14 * strength * scale * pattern[at]))
                if not shift:
                    continue
                chain.append(
                    f"rgbashift=rh={shift}:bh={-shift}:gv={int(shift / 3)}:"
                    f"enable='{_on(start + at * step, start + (at + 1) * step)}'")
            chain.append(f"noise=alls={int(min(60, 30 * strength))}:allf=t:{on}")
        elif name == "bw":
            chain.append(f"hue=s={max(0.0, 1.0 - strength):.2f}:{on}")
        elif name == "blur":
            chain.append(f"gblur=sigma={max(1.0, 11 * strength * scale):.2f}:{on}")
        elif name == "vhs":
            shift = max(1, int(round(4 * strength * scale)))
            chain.append(f"rgbashift=rh={shift}:bh={-shift}:{on}")
            chain.append(f"noise=alls={int(min(40, 14 * strength))}:allf=t:{on}")
            chain.append(f"eq=saturation=0.75:contrast=1.08:{on}")
        elif name == "grain":
            chain.append(f"noise=alls={int(min(60, 28 * strength))}:allf=t+u:{on}")
        elif name == "vignette":
            chain.append(f"vignette=angle=PI/{max(2.2, 3.4 / strength):.2f}:{on}")
        elif name == "negative":
            chain.append(f"negate={on}")
    return chain


def moving_filter(effects: Sequence[Tuple[float, float, str, float]],
                  width: int, height: int, fps: float) -> str:
    """One ``zoompan`` for every shake and zoom punch, or ``""`` when there
    is none. Outside their moments its zoom is 1 and its offset is the
    middle: the frame is where it was."""
    zooms, across, down = [], [], []
    for start, end, name, strength in sorted(effects):
        if end <= start or name not in _MOVING:
            continue
        on = _on(start, end, "it")
        along = _along(start, end, "it")
        since = f"(it-{start:.3f})"
        if name == "punch":
            zooms.append(f"{_PUNCH_ZOOM * strength:.4f}*pow(1-{along},2)*{on}")
            continue
        # The frame is zoomed a little so that its edges stay out of sight,
        # and the zoom dies away with the shake: held to the end, the picture
        # would snap back when the effect is over. The offset is a share of
        # the room the zoom leaves, so it dies away with it and never shows
        # an edge.
        zooms.append(f"{_SHAKE_ZOOM * strength:.4f}*(1-{along})*{on}")
        # Two speeds that do not line up: a jolt, not a wobble.
        across.append(f"0.9*sin(2*PI*17*{since})*cos(2*PI*5.3*{since})*{on}")
        down.append(f"0.9*sin(2*PI*13*{since}+1)*cos(2*PI*7.1*{since})*{on}")
    if not zooms:
        return ""
    zoom = "1+" + "+".join(zooms)
    x = "(iw-iw/zoom)/2" + (f"*(1+{'+'.join(across)})" if across else "")
    y = "(ih-ih/zoom)/2" + (f"*(1+{'+'.join(down)})" if down else "")
    return (f"zoompan=z='{zoom}':x='{x}':y='{y}':d=1:"
            f"s={int(width)}x{int(height)}:fps={fps:g}")
