"""A background for every scene of a cutout video.

A cast place is one picture; a story moves (a hillside, a room at night, the
lamp in the temple), and one picture behind every scene makes the whole video
look like one shot. So each scene's plan says, in a sentence, what its
background shows (``backdrop``: the setting only, nobody in it), and that is
drawn for the scene, in the video's style, 16:9, without people.

When the plan also names a cast place, its description leads the sentence,
so the scenes there agree with one another (the same purple curtains). The
place's picture is not given to the model as a reference: an edit model
redraws its reference almost as it is, the same view every time.

A plan with no ``backdrop`` (written before there were backdrops) shows its
cast place's picture, as before.

Where it lives: ``<task>/cutout/backdrops/<hash>.png``, the hash of what was
asked; the same sentence in the same style is drawn once.
"""

from __future__ import annotations

import hashlib
import io
import os
from typing import Optional

from loguru import logger
from PIL import Image

from app.services import cast, material, scene_editor
from app.services.scene_manifest import SceneError
from app.utils import utils

FOLDER = os.path.join("cutout", "backdrops")
SIZE = "1536x864"
#: What every backdrop is, whatever the scene: an empty stage for puppets.
STAGE = (
    "{what}. The place is empty, with no people and no animals in it. A wide"
    " view at eye level; the ground runs across the lower third of the picture,"
    " with open space in the middle where people could stand."
)


class BackdropError(SceneError):
    pass


def _place(task_id: str, place_id: Optional[str]) -> Optional[dict]:
    if not place_id:
        return None
    for one in cast.members(task_id):
        if one["id"] == place_id and one["kind"] == "place":
            return one
    return None


def sentence(task_id: str, plan: dict) -> str:
    """What is drawn for this plan: its backdrop, after its place's description."""
    what = " ".join(str(plan.get("backdrop") or "").split()).rstrip(".")
    place = _place(task_id, plan.get("place"))
    if place and place.get("description"):
        what = f"{place['name']}, {place['description'].rstrip('.')}: {what}"
    return what


def path_for(task_id: str, plan: dict) -> Optional[str]:
    """Where this plan's backdrop is (or will be); None for a plan without one."""
    if not str(plan.get("backdrop") or "").strip():
        return None
    template = scene_editor._image_prompt_template(scene_editor.load_params(task_id), None)
    digest = hashlib.sha256(f"{sentence(task_id, plan)}\n{template}".encode("utf-8")).hexdigest()[:14]
    return os.path.join(utils.task_dir(task_id), FOLDER, f"{digest}.png")


def ready(task_id: str, plan: dict) -> bool:
    path = path_for(task_id, plan)
    return path is None or os.path.isfile(path)


def draw(task_id: str, plan: dict) -> Optional[str]:
    """Draws the plan's backdrop if it is not drawn yet. Returns its path (None
    for a plan without one). Slow: the queue runs it."""
    target = path_for(task_id, plan)
    if target is None or os.path.isfile(target):
        return target
    params = scene_editor.load_params(task_id)
    template = scene_editor._image_prompt_template(params, None)
    try:
        with material.drawing_with(getattr(params, "image_model", "")):
            endpoint, model = material._openai_image_endpoint()
    except ValueError as exc:
        raise BackdropError(str(exc).strip("\n #")) from exc
    prompt = material._openai_image_prompt(STAGE.format(what=sentence(task_id, plan)), template,
                                           nobody=True)
    payload = {"model": model, "n": 1, "size": SIZE, "prompt": prompt}
    raw, failure = material._request_openai_image(endpoint, payload)
    if raw is None:
        raise BackdropError(f"the scene's background was not drawn: {failure}")
    os.makedirs(os.path.dirname(target), exist_ok=True)
    picture = Image.open(io.BytesIO(raw)).convert("RGB")
    picture.save(target)
    logger.info(f"backdrop drawn for {task_id}: {sentence(task_id, plan)[:80]}")
    return target
