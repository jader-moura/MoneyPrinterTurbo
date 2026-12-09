"""A cutout episode: every scene planned, rendered by Blender, and on the timeline.

Each scene of the video becomes a clip, the way a Wan clip does
(``scene_video._place``): the clip is the scene's material, the picture it
replaces goes into the scene's history ("Earlier pictures" puts it back), and
the scene is locked against batch redraws. The existing assembly does the
rest, unchanged: the narration under every scene, the subtitles, the music,
the sound effects, titles and cards, the transitions.

A scene's clip is rendered silent and exactly as long as the scene's window
in the narration (``scene.timing``), so the narration laid under it stays in
sync. ``preview`` renders at half size for a quick look at the whole episode;
the final render is full size. Both have the hand-made finish (static paper
grain, a slight vignette, ``scene.FINISH``).

The queue runs the work (``jobs``): ``plan`` (the language model writes the
scene's plan, ``planner``), ``backdrop`` (the image server draws the scene's
background, ``backdrops``), ``render`` (Blender, full size) and ``preview``
(half size). ``queue_all`` puts the whole video in the queue, in order: every
plan (a plan is written with the one before it in view), then every
backdrop, then every render, so the language model and the image server
each have the graphics card once, not in turns.
"""

from __future__ import annotations

import hashlib
import os
import shutil
from typing import Any

from loguru import logger

from app.services import scene_editor, scene_manifest, scene_regen_queue
from app.services.cutout import backdrops, planner, scene
from app.services.scene_manifest import SceneError
from app.utils import utils


def _index_of(task_id: str, anchor: str) -> int:
    """A scene's position from its id (scenes move while work waits)."""
    for position, record in enumerate(scene_manifest.load(task_id)["scenes"]):
        if scene_manifest.scene_id(record) == anchor:
            return position
    raise SceneError("that scene is no longer in the video")


def _free_for_llm() -> None:
    """The image server's model and the language model do not fit on the card
    together: the image server lets go before a plan is written."""
    from app.services import scene_video

    scene_video._free_the_card()


def plan_scene(task_id: str, anchor: str) -> str:
    at = _index_of(task_id, anchor)
    _free_for_llm()
    plan = planner.write_and_keep(task_id, at)
    who = ", ".join(one["who"] for one in plan["characters"]) or "nobody"
    where = plan.get("backdrop") or plan.get("place")
    return f"planned: {who}; {str(where)[:60]}; camera {plan['camera']['move']}"


def draw_backdrop(task_id: str, anchor: str) -> str:
    at = _index_of(task_id, anchor)
    plan = scene.plan_of(task_id, at)
    if not plan:
        raise SceneError(f"scene {at + 1} has no plan yet; write it first")
    if backdrops.ready(task_id, plan):
        return "background already drawn" if plan.get("backdrop") else "the cast's place"
    from app.services import llm

    llm.unload_ollama_model()
    backdrops.draw(task_id, plan)
    return "background drawn"


def render_scene(task_id: str, anchor: str, *, preview: bool = False) -> str:
    at = _index_of(task_id, anchor)
    plan = scene.plan_of(task_id, at)
    if not plan:
        raise SceneError(f"scene {at + 1} has no plan yet; write it first")
    if not backdrops.ready(task_id, plan):
        draw_backdrop(task_id, anchor)
    rendered = scene.render(task_id, at, plan, preview=False) if not preview else _half(task_id, at, plan)
    target = place(task_id, anchor, rendered, preview=preview)
    return f"{'preview' if preview else 'clip'} on the timeline ({os.path.basename(target)})"


def _half(task_id: str, at: int, plan: dict) -> str:
    """Half size, silent: the whole episode quickly, to check its flow."""
    from app.services.cutout import blender

    _scene_json, path = scene.compose(task_id, at, plan, with_audio=False)
    out = os.path.join(os.path.dirname(path), "draft.mp4")
    try:
        blender.render(path, out, scale=0.5, samples=12)
    except blender.BlenderError as exc:
        raise scene.PlanError(str(exc)) from exc
    return out


def place(task_id: str, anchor: str, rendered: str, *, preview: bool = False) -> str:
    """Puts the rendered clip on the scene, as its material. The picture or clip
    it replaces goes into the scene's history."""
    with open(rendered, "rb") as handle:
        digest = hashlib.sha256(handle.read()).hexdigest()[:10]
    target = os.path.join(utils.task_dir(task_id),
                          f"cutout-{anchor}-{'draft-' if preview else ''}{digest}.mp4")
    shutil.copyfile(rendered, target)
    with scene_editor._editing(task_id):
        scenes = scene_editor._scenes_or_fail(task_id)
        at = next((n for n, r in enumerate(scenes) if scene_manifest.scene_id(r) == anchor), None)
        if at is None:
            raise SceneError("that scene is no longer in the video")
        record = scenes[at]
        still = str((record.get("video") or {}).get("still") or record.get("material") or "")
        scene_manifest.remember_material(record)
        record["material"] = target
        record["kind"] = scene_manifest.material_kind(target)
        made = {"mode": "cutout", "file": os.path.basename(target)}
        if still and (record.get("video") or {}).get("mode") != "cutout":
            made["still"] = scene_manifest.material_key(still)
        record["video"] = made
        record.pop("animate", None)
        record.pop("trim_start", None)
        record["locked"] = True
        scene_manifest.save_scenes(task_id, scenes)
    logger.info(f"scene {at + 1} of {task_id} is now a cutout clip ({os.path.basename(target)})")
    return target


def queue_all(task_id: str, *, preview: bool = False, replan: bool = False) -> dict:
    """Queues a plan for every scene that has none (or all, ``replan``), then a
    render of every scene. Returns {"plans", "renders"}."""
    scenes = scene_manifest.load(task_id)["scenes"]
    if not scenes:
        raise SceneError("this video has no scenes yet")
    planner.prompt_for(task_id, 0)  # says now, not in the queue, if nothing is rigged
    plans = renders = 0
    for position, record in enumerate(scenes):
        anchor = scene_manifest.scene_id(record)
        label = f"scene {position + 1}"
        if replan or not scene.plan_of(task_id, position):
            scene_regen_queue.enqueue_cutout(task_id, anchor, "plan", label)
            plans += 1
    for position, record in enumerate(scenes):
        scene_regen_queue.enqueue_cutout(task_id, scene_manifest.scene_id(record), "backdrop",
                                         f"scene {position + 1}")
    for position, record in enumerate(scenes):
        anchor = scene_manifest.scene_id(record)
        scene_regen_queue.enqueue_cutout(task_id, anchor, "preview" if preview else "render",
                                         f"scene {position + 1}")
        renders += 1
    return {"plans": plans, "renders": renders}


def status(task_id: str) -> list[dict]:
    """Each scene: whether it has a plan, and whether its material is a cutout clip."""
    found = []
    for position, record in enumerate(scene_manifest.load(task_id)["scenes"]):
        made = (record.get("video") or {}).get("mode")
        found.append({"index": position, "id": scene_manifest.scene_id(record),
                      "planned": bool((record.get("cutout") or {}).get("plan")),
                      "clip": made == "cutout",
                      "draft": made == "cutout" and "-draft-" in str(record.get("material") or "")})
    return found

