"""What a cutout video asks of its pictures.

The look itself is an image style preset (``cutout_cartoon``, ``cutout_paper``
in ``app.models.image_style``), chosen per video like any other style. A video
in one of them draws its cast's people in the pose the layer split needs: the
whole figure, from the front, arms a little away from the body and nothing over
the face or hands, so head, arms and body can be cut apart and turned; on a
plain background, so it comes off cleanly.
"""

from __future__ import annotations

from typing import Any

from app.models import image_style

#: How a cutout character stands in its own picture. Compared on Qwen-Image-
#: Edit-2511: told only "arms slightly away from the body", three of four
#: candidates had their arms against the robe, which the split cannot cut
#: apart; the gap is said outright. Faces came back wrinkled and a shadow sat
#: under the feet, so flat colour and "no shadow" are said here too.
CHARACTER_POSE = (
    "One person alone, full body from head to feet, front view, standing"
    " straight, arms held a little out from the sides so that the background"
    " shows between each arm and the body, empty open hands, neutral face,"
    " mouth closed, eyes open, short hair or head covering, nothing"
    " overlapping the face or hands, flat colours with no shading or"
    " wrinkles, no shadow on the ground, centred, on a plain solid light grey"
    " background"
)
#: Candidates one request draws, to choose one from.
DEFAULT_CANDIDATES = 4
MOST_CANDIDATES = 6


def is_cutout(template: Any) -> bool:
    return image_style.is_cutout(template)


def character_prompt(description: str) -> str:
    """The subject of a cutout character's picture; the video's style is added
    around it like any other picture's."""
    look = " ".join(str(description or "").split()).rstrip(" .")
    return f"{look}. {CHARACTER_POSE}" if look else CHARACTER_POSE
