"""Video scenes: chosen scenes become generated clips, all in one batch.

Why a batch, and why no picture may be drawn beside it
------------------------------------------------------
A clip takes about six minutes on a 16 GB card (Wan 2.2 A14B, 4-step, 832x480)
and needs the whole card plus about 20 GB of host memory. The image server
cannot draw while that is going on, and neither can the language model. So
video is not queued a scene at a time like pictures are: the user marks every
scene that should move, then starts one batch. While it runs, everything that
draws a picture is refused (``refuse_while_running``); the rest of the editor
(scene edits, rendering, other videos) carries on, and the progress window can
be hidden.

Two ways to make a clip, chosen per scene:

``image``  animate the scene's own picture (image-to-video). The clip starts on
           that picture, so the look the user already approved is kept.
``text``   draw a clip from the scene's prompt alone (text-to-video).

How the card changes hands
--------------------------
The models do not live in this process or in the image server. A worker
process is started for a few clips at a time
(``local_services/wanvideo/worker.py``), and its exit is what returns the
memory. Before the first one starts, the image server is asked to drop its
model and Ollama to drop its own; the image server loads its model again by
itself the next time a picture is asked for.

A few clips per process because the worker holds one of the model's two halves
at a time: it draws the first half of every clip it was given, swaps, then
draws the second half. Nothing is finished until the swap, so a small group
keeps the first result, and what a stop throws away, to a few clips.

How a clip fits its scene
-------------------------
The model draws at most 81 frames at 16 fps, a little over five seconds, and
most narrated scenes are longer. A clip is therefore slowed to cover its scene
(up to ``MAX_STRETCH``) and brought to the renderer's 30 fps with motion
interpolation, so slow does not mean juddering. A scene too long even for that
is refused when it is marked, with the limit named.
"""

from __future__ import annotations

import json
import math
import os
import random
import shutil
import subprocess
import threading
import time
from typing import Any, Optional
from urllib.parse import urlparse

import requests
from loguru import logger

from app.config import config
from app.services import (
    edit_history, llm, material, scene_editor, scene_manifest, timeline,
)
from app.services.scene_manifest import SceneError
from app.utils import utils

MODES = scene_manifest.VIDEO_MODES

#: What the model draws: frames per second, and the most and fewest frames.
FPS = 16
MAX_FRAMES = 81
MIN_FRAMES = 17
#: How far a clip may be slowed to cover its scene. At 2x a five-second clip
#: covers ten; slower than that reads as slow motion rather than as footage.
MAX_STRETCH = 2.0
# The other way: a clip longer than its scene can be played up to this much
# faster so that all of it is seen. Faster than that reads as a fault.
MAX_SPEED_UP = 2.0
# A clip this close to its scene's length already fits.
FITS_WITHIN = 0.4
#: The frame rate clips are delivered at, which is the renderer's own.
OUT_FPS = 30
#: Close to 480p in each shape, in multiples of 16 as the model requires.
SIZES = {"16:9": (832, 480), "9:16": (480, 832), "1:1": (624, 624)}
#: Measured on an RTX 5060 Ti for a full 81-frame clip, loading aside.
TYPICAL_CLIP_SECONDS = 360
#: What one worker process costs before and between drawing: the text encoder
#: and each half of the model are read from disk once.
TYPICAL_GROUP_SECONDS = 150
#: How many clips one worker process is given.
CLIPS_PER_GROUP = 4
#: Denoising steps a clip reports. Decoding follows them and takes about as
#: long as one, so progress within a clip is counted out of one more.
STEPS = 4

WORK_DIR = "wan-work"
WORKER = os.path.join(
    utils.root_dir(), "local_services", "wanvideo", "worker.py"
)

WAITING, RUNNING, DONE, FAILED, STOPPED = "waiting", "running", "done", "failed", "stopped"
#: A batch for another video, waiting for the one that has the card.
QUEUED = "queued"
#: How many batches that ended, and were followed by another, are remembered.
ENDED_KEPT = 8


#: Added to what a scene needs when its clip is fitted. The timeline clamps a
#: scene to the length of its material, so a clip a frame short would shorten
#: the scene; a few frames over are simply not shown.
SPARE_SECONDS = 0.15


def _motion_seconds(frames: int) -> float:
    """How much footage a clip of this many frames really delivers.

    Two frames fewer than drawn. N frames span N-1 intervals, and motion
    interpolation needs a frame after the one it is filling towards, so it
    stops one interval early: measured, an 81-frame clip slowed to cover
    7.30s came out 7.13s long.
    """
    return max(1, frames - 2) / FPS


def max_scene_seconds() -> float:
    """The longest scene one clip can cover."""
    return math.floor((_motion_seconds(MAX_FRAMES) * MAX_STRETCH - SPARE_SECONDS) * 10) / 10


def frames_for(source_seconds: float) -> int:
    """How many frames to draw for this much footage. Always 4k+1, as Wan needs."""
    # Two more than the footage is long, for the reason in ``_motion_seconds``.
    wanted = math.ceil((max(0.0, source_seconds) + SPARE_SECONDS) * FPS) + 2
    frames = math.ceil(max(0, wanted - 1) / 4) * 4 + 1
    return max(MIN_FRAMES, min(MAX_FRAMES, frames))


# ---------------------------------------------------------------------------
# Can this machine do it at all
# ---------------------------------------------------------------------------


def interpreter() -> str:
    """The Python that runs the worker, or "" when there is none.

    The image server's interpreter: it is the one with a torch built for this
    card. Named outright in ``wan_video_python`` or ``GEN_PYTHON``, otherwise
    looked for where ``scripts/start-local.sh`` looks for the image server's.
    Never the app's own: its torch, if it has one, is usually CPU-only.
    """
    root = utils.root_dir()
    candidates = [
        str(config.app.get("wan_video_python", "") or "").strip(),
        str(os.environ.get("GEN_PYTHON", "") or "").strip(),
        os.path.join(root, "local_services", "genserver", ".venv", "Scripts", "python.exe"),
        os.path.join(root, "local_services", "genserver", ".venv", "bin", "python"),
        os.path.join(root, "..", "video-generator", "scripts", "genserver", ".venv",
                     "Scripts", "python.exe"),
        os.path.join(root, "..", "video-generator", "scripts", "genserver", ".venv",
                     "bin", "python"),
    ]
    for candidate in candidates:
        if candidate and os.path.isfile(os.path.expanduser(candidate)):
            return os.path.abspath(os.path.expanduser(candidate))
    return ""


def availability() -> dict:
    """Whether video scenes can be made here, and if not, what is missing."""
    if not os.path.isfile(WORKER):
        return {"available": False, "reason": "the video worker is not installed"}
    if not interpreter():
        return {
            "available": False,
            "reason": "no Python with a GPU build of torch was found; set "
                      "wan_video_python in config.toml to the image server's interpreter",
        }
    try:
        utils.get_ffmpeg_binary()
    except Exception as exc:  # noqa: BLE001 - whatever it is, it is the reason
        return {"available": False, "reason": f"ffmpeg is not available: {exc}"}
    return {"available": True, "reason": ""}


# ---------------------------------------------------------------------------
# The batch
# ---------------------------------------------------------------------------


class _Batch:
    def __init__(self, task_id: str, clips: list[dict], state: str = RUNNING) -> None:
        self.task_id = task_id
        self.clips = clips
        self.state = state
        self.error = ""
        self.phase = "preparing"
        self.note = ("Freeing the graphics card" if state == RUNNING
                     else "Waiting for the video ahead")
        # Set when it waited in the queue: its scenes are read again when its
        # turn comes, because the video may have been edited in the meantime.
        self.waited = state == QUEUED
        self.started_at = time.time()
        self.finished_at = 0.0
        self.current: Optional[dict] = None
        self.groups_left = 0
        self.stopping = False
        self.process: Optional[subprocess.Popen] = None


_LOCK = threading.Lock()
#: The batch that has the card, or the last one that had it.
_BATCH: Optional[_Batch] = None
#: Batches for other videos, in the order they were asked for. One video at a
#: time has the card; the next starts by itself when that one ends.
_QUEUE: list[_Batch] = []
#: Batches that ended and were followed by another, so the editor of that
#: video can still say how it went. Newest last.
_ENDED: list[_Batch] = []
# Videos whose "animate all pictures" was asked for while pictures were still
# being drawn: it starts by itself when the last picture is done. And, for a
# video whose turn came and could not start, why.
_AFTER_PICTURES: dict[str, float] = {}
_AFTER_PICTURES_FAILED: dict[str, str] = {}
AFTER_PICTURES_POLL = 2.0


def running() -> bool:
    with _LOCK:
        return _BATCH is not None and _BATCH.state == RUNNING


def refuse_while_running() -> None:
    """Raises while a batch runs. Everything that draws a picture goes through this.

    For every task, not only the one being animated: the reason is the
    graphics card, and there is one. Drawing needs the image server to load its
    model back, which the batch has just asked it to drop. Everything that
    does not draw (editing scenes, rendering, opening other videos) carries on.
    """
    with _LOCK:
        batch = _BATCH
        if batch is None or batch.state != RUNNING:
            return
        done = sum(1 for clip in batch.clips if clip["state"] in (DONE, FAILED))
        total = len(batch.clips)
    raise scene_editor.SceneBusyError(
        f"video scenes are being made ({done} of {total} finished) and they need "
        "the whole graphics card, so no picture can be drawn until they finish "
        "or are stopped"
    )


def refuse_for_task(task_id: str) -> None:
    """Raises while a batch is making clips for this very video.

    For the one thing that must not happen under it: the video being deleted
    while clips are still being written into its folder.
    """
    with _LOCK:
        batch = _BATCH
        waiting = any(one.task_id == str(task_id) for one in _QUEUE)
        making = (batch is not None and batch.state == RUNNING
                  and batch.task_id == str(task_id))
    if making:
        raise scene_editor.SceneBusyError(
            "video scenes are being made for this video; wait for them to finish, "
            "or stop them first"
        )
    if waiting:
        raise scene_editor.SceneBusyError(
            "this video is waiting its turn to have video scenes made; take it "
            "out of the queue first"
        )


def snapshot() -> dict:
    """The batch as the editor shows it. Also says whether one can be started."""
    state = availability()
    payload: dict[str, Any] = {
        **state,
        "running": False,
        "typical_clip_seconds": TYPICAL_CLIP_SECONDS,
        "typical_group_seconds": TYPICAL_GROUP_SECONDS,
        "clips_per_group": CLIPS_PER_GROUP,
        "max_scene_seconds": round(max_scene_seconds(), 2),
    }
    with _LOCK:
        now = time.time()
        if _BATCH is not None:
            payload.update(_describe(_BATCH, now))
        # Every video waiting, and when its turn is likely to come: after what
        # is left of the one running and all of those ahead of it.
        ahead = payload.get("remaining", 0) if payload["running"] else 0
        queue = []
        for position, waiting in enumerate(_QUEUE, start=1):
            queue.append({
                **_describe(waiting, now),
                "position": position,
                "starts_in": round(ahead),
                "seconds": round(_expected_seconds(waiting.clips)),
            })
            ahead += _expected_seconds(waiting.clips)
        payload["queue"] = queue
        payload["ended"] = [
            {**_describe(ended, now), "ended": True} for ended in _ENDED
        ]
        payload["after_pictures"] = sorted(_AFTER_PICTURES)
        payload["after_pictures_failed"] = dict(_AFTER_PICTURES_FAILED)
    return payload


def _expected_seconds(clips: list[dict]) -> float:
    """How long a batch that has not started is likely to take."""
    groups = sum(
        -(-sum(1 for clip in clips if clip["mode"] == mode) // CLIPS_PER_GROUP)
        for mode in MODES
    )
    frames = sum(clip["frames"] for clip in clips)
    return frames * TYPICAL_CLIP_SECONDS / MAX_FRAMES + groups * TYPICAL_GROUP_SECONDS


def _describe(batch: _Batch, now: float) -> dict:
    """One batch as the editor shows it. Called with the lock held."""
    clips = [dict(clip) for clip in batch.clips]
    current = batch.current["id"] if batch.current else ""

    # Work is counted in frames: a clip of fewer frames is that much
    # quicker. A clip part-way through counts for the steps it has had,
    # with decoding as one more.
    def progress(clip: dict) -> float:
        if clip["state"] in (DONE, FAILED, STOPPED):
            return 1.0
        return min(clip.get("step", 0), STEPS) / (STEPS + 1)

    worked = sum(clip["frames"] * progress(clip) for clip in clips if clip["state"] != FAILED)
    left = sum(clip["frames"] * (1 - progress(clip)) for clip in clips)
    elapsed = 0.0 if batch.state == QUEUED else (
        (batch.finished_at or now) - batch.started_at)
    if worked >= MAX_FRAMES:
        # A full clip's worth is behind us: go by what this machine did,
        # loading included.
        remaining = left * elapsed / worked
    else:
        remaining = (left * TYPICAL_CLIP_SECONDS / MAX_FRAMES
                     + batch.groups_left * TYPICAL_GROUP_SECONDS)
    return {
        "running": batch.state == RUNNING,
        "task_id": batch.task_id,
        "state": batch.state,
        "error": batch.error,
        "phase": batch.phase,
        "note": batch.note,
        "stopping": batch.stopping,
        "total": len(clips),
        "done": sum(1 for clip in clips if clip["state"] == DONE),
        "failed": sum(1 for clip in clips if clip["state"] == FAILED),
        "current": current,
        "steps": STEPS,
        "elapsed": round(elapsed, 1),
        "remaining": round(remaining) if batch.state == RUNNING else 0,
        "clips": [
            {
                "id": clip["id"], "scene": clip["index"], "mode": clip["mode"],
                "state": clip["state"], "error": clip.get("error", ""),
                "step": clip.get("step", 0),
            }
            for clip in clips
        ],
    }


# ---------------------------------------------------------------------------
# Choosing scenes
# ---------------------------------------------------------------------------


def _still_of(task_id: str, scene: dict) -> str:
    """The picture to animate for this scene, or "" when it has none.

    A scene that is already a video clip is animated again from the picture it
    was made from, not from a frame of the clip.
    """
    name = str((scene.get("video") or {}).get("still") or scene.get("material") or "")
    if not name:
        return ""
    try:
        resolved = scene_manifest.resolve_material(task_id, name)
    except SceneError:
        return ""
    if scene_manifest.material_kind(resolved) == "image":
        return resolved
    return timeline.source_image_for(task_id, resolved) or ""


def file_to_show(task_id: str, index: Any) -> dict:
    """The file a person means by "this scene's picture", to point at in the folder.

    That is the image itself, not the clip the scene plays: a picture is stored
    as a clip named by a digest, and a video scene plays a generated clip, but
    the file to take somewhere else is the image both came from. A scene with
    no image behind it (footage, a clip drawn from the prompt) shows what it
    plays.
    """
    scenes = scene_editor._scenes_or_fail(task_id)
    scene = scenes[scene_editor._scene_at(scenes, index)]
    still = _still_of(task_id, scene)
    if still:
        return {"file": os.path.basename(still), "what": "picture"}
    name = scene_manifest.material_key(scene.get("material"))
    if not name:
        raise SceneError(
            f"scene {int(scene.get('index', 0)) + 1} has no picture yet, so there "
            "is no file to show")
    return {"file": name, "what": "video"}


def _plan_clip(task_id: str, params, scene: dict, mode: str) -> dict:
    """Everything the worker needs for one scene, or a named reason it cannot."""
    number = int(scene.get("index", 0)) + 1
    if mode not in MODES:
        raise SceneError(f"video mode must be one of {', '.join(MODES)}, got {mode!r}")

    speed = float(getattr(params, "video_clip_speed", 1.0) or 1.0)
    if str(scene.get("material") or "").strip():
        on_screen = scene_editor._on_screen_seconds(task_id, scene)
    else:
        on_screen = float(scene.get("duration") or scene.get("clip_duration") or 0) or 5.0
    needed = on_screen * max(speed, 1e-6)
    if needed > max_scene_seconds() + 1e-6:
        raise SceneError(
            f"scene {number} is on screen for {on_screen:.1f}s and a video scene can "
            f"cover at most {max_scene_seconds():.1f}s; shorten or split it first"
        )

    term = str(scene.get("keyword") or "").strip() or scene_editor.suggested_keyword(
        task_id, int(scene.get("index", 0)))
    if not term:
        raise SceneError(f"scene {number} has no prompt to make a video from")
    # The video model is shown the scene's picture, not the cast's: whoever
    # the prompt names (``@maria``) is described in the cast's words.
    from app.services import cast

    term = cast.in_words(task_id, term)

    clip = {
        "id": scene_manifest.scene_id(scene) or scene_manifest.new_scene_id(),
        "index": int(scene.get("index", 0)),
        "mode": mode,
        "needed": round(needed, 3),
        "frames": frames_for(needed),
        "seed": random.randint(1, 2**31 - 1),
        "state": WAITING,
    }
    if mode == "image":
        still = _still_of(task_id, scene)
        if not still:
            raise SceneError(
                f"scene {number} has no picture to animate (stock footage and "
                "uploaded videos have none); make it from the prompt instead"
            )
        clip["image"] = still
        # The picture already carries the style; the prompt only says what is
        # in it, which is what the model needs to move it plausibly.
        clip["prompt"] = term
    else:
        template = scene_editor._image_prompt_template(params, scene.get("image_style"))
        clip["prompt"] = material._openai_image_prompt(term, template)

    aspect = scene_editor._enum_value(getattr(params, "video_aspect", "")) or "9:16"
    clip["width"], clip["height"] = SIZES.get(aspect, SIZES["9:16"])
    return clip


def mark(task_id: str, index: Any, mode: str) -> dict:
    """Mark a scene to become a video clip in the next batch, or unmark it ("").

    Checked now rather than when the batch starts: a scene with no picture to
    animate, or one too long for a clip, should be said on the click and not
    discovered forty minutes into a batch.
    """
    scene_editor._require_idle(task_id)
    wanted = str(mode or "").strip()
    with scene_editor._editing(task_id):
        scenes = scene_editor._scenes_or_fail(task_id)
        position = scene_editor._scene_at(scenes, index)
        candidate = dict(scenes[position])
    if wanted:
        _plan_clip(task_id, scene_editor.load_params(task_id), candidate, wanted)
    with scene_editor._editing(task_id):
        scenes = scene_editor._scenes_or_fail(task_id)
        position = scene_editor._locate_scene(
            scenes, position, scene_manifest.scene_id(candidate))
        scene = scenes[position]
        if wanted:
            scene["animate"] = wanted
        else:
            scene.pop("animate", None)
        scene_manifest.save_scenes(task_id, scenes)
        return scene


#: Narration running this much past the end of a video clip gets a scene of
#: its own. Less stays on the clip's last frame, which reads as a held shot.
LONGEST_HOLD = 1.5

#: What the prompt of a scene added after a clip is asked to keep.
_CONTINUES = (
    "This picture continues the one before it. Keep every person exactly as "
    "the current prompt describes them (age, build, hair, face, clothes), and "
    "the same place and time. Change only the moment, the action and the "
    "angle, to show what this line says."
)


def _footage_seconds(task_id: str, scene: dict, speed: float) -> float:
    """How long the clip itself plays in the video, before its last frame holds."""
    timing = scene_manifest.scene_timing(scene)
    path = scene_manifest.resolve_material(task_id, scene.get("material"))
    left = timeline.probe_duration(path) - timing["trim_start"]
    return max(0.0, left / max(speed, 1e-6))


def scenes_for_held_clips(
    task_id: str, *, longest_hold: float = LONGEST_HOLD,
    write_prompts: bool = True, progress=None,
) -> dict:
    """An empty scene after each video clip the narration outlasts.

    A video in another language is read at another pace, so a scene can last
    longer than the clip drawn for it, and the clip then stops on its last
    frame. Each clip held for at least ``longest_hold`` seconds ends where its
    footage ends, and a new scene, with nothing drawn yet, takes the rest of
    that time: the narration, subtitles and direction keep every moment they
    had. The new scene starts from the prompt of the clip it follows, so it
    shows the same people, and is then rewritten for the words said over it
    (``write_prompts``). Drawing it, and making it a clip, is left to the
    user, as for any scene still to draw.

    Returns {"added": [{"id", "after", "seconds", "prompt"}], "notes"}.
    """
    scene_editor._require_idle(task_id)
    refuse_for_task(task_id)
    speed = float(getattr(scene_editor.load_params(task_id), "video_clip_speed", 1.0) or 1.0)
    added: list[dict] = []
    with scene_editor._editing(task_id):
        scenes = scene_editor._scenes_or_fail(task_id)
        result: list[dict] = []
        for scene in scenes:
            result.append(scene)
            if not isinstance(scene.get("video"), dict):
                continue
            if not str(scene.get("material") or "").strip():
                continue
            duration = scene_manifest.scene_timing(scene)["duration"]
            if duration is None:
                continue
            try:
                footage = _footage_seconds(task_id, scene, speed)
            except SceneError:
                continue
            extra = float(duration) - footage
            if footage <= 0 or extra < longest_hold:
                continue
            scene["duration"] = round(footage, 3)
            new = {
                "index": 0,
                "id": scene_manifest.new_scene_id(),
                "keyword": str(scene.get("keyword") or ""),
                "narration": "",
                "material": "",
                "kind": "",
                "source": str(scene.get("source") or ""),
                "clip_duration": scene.get("clip_duration"),
                "locked": False,
                "duration": round(extra, 3),
            }
            for kept in ("cast", "image_style", "image_model"):
                if scene.get(kept):
                    new[kept] = scene[kept]
            # A clip of the user's own played after this scene now comes after
            # the new one, where the cut it was placed at now is.
            clip = scene.get("media")
            if isinstance(clip, dict) and clip.get("at") == "after":
                new["media"] = scene.pop("media")
            result.append(new)
            added.append({
                "id": new["id"],
                "after": scene_manifest.scene_id(scene),
                "seconds": new["duration"],
                "prompt": new["keyword"],
            })
        if added:
            with edit_history.labelled("Add scenes for the longer narration"):
                scene_manifest.save_scenes(task_id, result)
    logger.info(f"{task_id}: {len(added)} scene(s) added after held clips")

    notes: list[str] = []
    if write_prompts:
        for number, one in enumerate(added, 1):
            if progress:
                progress(number - 1, len(added))
            scenes = scene_manifest.load(task_id)["scenes"]
            try:
                position = scene_editor._locate_scene(scenes, 0, one["id"])
                prompt = scene_editor.suggest_image_prompt(
                    task_id, position, direction=_CONTINUES, current=one["prompt"])
            except SceneError as exc:
                notes.append(f"scene {one['id']}: kept the prompt it follows ({exc})")
                continue
            prompt = str(prompt or "").strip()
            if not prompt:
                continue
            scene_editor.update_scene(task_id, position, keyword=prompt)
            one["prompt"] = prompt
        if progress:
            progress(len(added), len(added))
    return {"added": added, "notes": notes}


def pictures(task_id: str) -> dict:
    """Which scenes "animate all pictures" would animate, and which it cannot.

    Every still picture that is not already a video and not already marked. A
    scene too long for a clip is left out and named, as it would be if it were
    marked by hand. Maps and scenes with nothing drawn yet are not pictures to
    animate and are passed over without a word.

    So is a picture that was not drawn: a photograph from the web used as it
    is, or a picture the user uploaded. Those are real pictures someone chose
    on purpose, and "all pictures" must not turn them into generated motion
    behind the user's back. They can still be marked by hand, one at a time.
    """
    params = scene_editor.load_params(task_id)
    found, skipped = [], []
    for scene in scene_editor._scenes_or_fail(task_id):
        if scene.get("animate") in MODES or scene.get("video"):
            continue
        if (scene.get("direction") or {}).get("map"):
            continue
        if not str(scene.get("material") or "").strip():
            continue
        if str(scene.get("source") or "") == "local":
            continue
        if not _still_of(task_id, scene):
            continue
        try:
            _plan_clip(task_id, params, scene, "image")
        except SceneError as exc:
            skipped.append({"scene": int(scene.get("index", 0)), "reason": str(exc)})
            continue
        found.append(int(scene.get("index", 0)))
    return {"scenes": found, "skipped": skipped}


def _mark_pictures(task_id: str) -> int:
    """Mark every picture `pictures` names, exactly as a mark by hand would."""
    wanted = set(pictures(task_id)["scenes"])
    with scene_editor._editing(task_id):
        scenes = scene_editor._scenes_or_fail(task_id)
        for scene in scenes:
            if int(scene.get("index", -1)) in wanted and scene.get("animate") not in MODES:
                scene["animate"] = "image"
        if wanted:
            scene_manifest.save_scenes(task_id, scenes)
    return len(wanted)


# ---------------------------------------------------------------------------
# Running it
# ---------------------------------------------------------------------------


def start(task_id: str, everything: bool = False) -> dict:
    """Start one batch for every marked scene of this task.

    With `everything`, every still picture is marked first, so the batch
    animates the whole video in one go.

    While another video's batch has the card, this one is queued: it starts by
    itself when the ones ahead of it have ended.

    `everything` asked for while pictures are still being drawn does not start
    and is not refused: it is remembered, and starts by itself when the last
    picture is done — the pictures drawn in the meantime included.
    """
    global _BATCH
    scene_editor._require_idle(task_id)
    state = availability()
    if not state["available"]:
        raise SceneError(f"video scenes cannot be made here: {state['reason']}")

    # Pictures still being drawn hold the card, and the batch is about to ask
    # the image server to drop its model. The same queue records narration
    # lines again, and the voice is on that card too.
    from app.services import scene_regen_queue

    waiting = scene_regen_queue.snapshot()
    if waiting["busy"]:
        active = [job for job in waiting.get("jobs") or []
                  if job.get("state") in ("queued", "running")]
        if everything:
            _start_after_pictures(task_id)
            return snapshot()
        voice_only = bool(active) and all(
            job.get("kind") == scene_regen_queue.NARRATION for job in active)
        raise scene_editor.SceneBusyError(
            ("narration lines are still being recorded" if voice_only
             else "pictures are still being drawn")
            + "; wait for the queue to finish before making video scenes"
        )

    if everything:
        _mark_pictures(task_id)
    params = scene_editor.load_params(task_id)
    scenes = scene_editor._scenes_or_fail(task_id)
    marked = [scene for scene in scenes if scene.get("animate") in MODES]
    if not marked:
        raise SceneError("no scene is marked to become a video; mark some first")
    clips = [_plan_clip(task_id, params, scene, scene["animate"]) for scene in marked]

    task_id = str(task_id)
    with _LOCK:
        busy = _BATCH is not None and _BATCH.state == RUNNING
        if busy and _BATCH.task_id == task_id:
            raise scene_editor.SceneBusyError(
                "video scenes are already being made for this video")
        if any(waiting.task_id == task_id for waiting in _QUEUE):
            raise scene_editor.SceneBusyError(
                "this video is already waiting its turn to have video scenes made")
        # A new batch for this video replaces what is remembered of its last.
        _ENDED[:] = [ended for ended in _ENDED if ended.task_id != task_id]
        if busy:
            _QUEUE.append(_Batch(task_id, clips, state=QUEUED))
            position = len(_QUEUE)
        else:
            if _BATCH is not None and _BATCH.task_id != task_id:
                _remember_ended(_BATCH)
            batch = _Batch(task_id, clips)
            _BATCH = batch
    if busy:
        logger.success(
            f"queued {len(clips)} video scene(s) for task {task_id}, "
            f"number {position} in line")
        return snapshot()
    threading.Thread(
        target=_run, args=(batch,), name="scene-video-batch", daemon=True
    ).start()
    logger.success(f"started {len(clips)} video scene(s) for task {task_id}")
    return snapshot()


def _start_after_pictures(task_id: str) -> None:
    """Remember that every picture of this video is to be animated as soon as
    nothing is being drawn any more, and watch for that moment."""
    task_id = str(task_id)
    with _LOCK:
        already = task_id in _AFTER_PICTURES
        _AFTER_PICTURES[task_id] = time.time()
        _AFTER_PICTURES_FAILED.pop(task_id, None)
    if already:
        return
    threading.Thread(
        target=_wait_for_pictures, args=(task_id,),
        name="scene-video-after-pictures", daemon=True,
    ).start()
    logger.info(f"task {task_id}: every picture is animated once they are all drawn")


def _wait_for_pictures(task_id: str) -> None:
    from app.services import scene_regen_queue

    while True:
        with _LOCK:
            if task_id not in _AFTER_PICTURES:
                return  # the user changed their mind
        try:
            if not scene_regen_queue.snapshot()["busy"]:
                break
        except Exception as exc:  # pragma: no cover - keep waiting
            logger.debug(f"could not read the picture queue: {exc}")
        time.sleep(AFTER_PICTURES_POLL)
    with _LOCK:
        if _AFTER_PICTURES.pop(task_id, None) is None:
            return
    try:
        # More may have been queued in that instant; `start` then waits again.
        start(task_id, everything=True)
    except Exception as exc:
        logger.warning(f"task {task_id}: its pictures could not be animated: {exc}")
        with _LOCK:
            _AFTER_PICTURES_FAILED[task_id] = str(exc)


def stop() -> dict:
    """Stop the batch. Clips already finished stay; the rest stay marked."""
    with _LOCK:
        batch = _BATCH
        if batch is None or batch.state != RUNNING:
            raise SceneError("no video scenes are being made")
        batch.stopping = True
        batch.note = "Stopping"
        process = batch.process
    _end_process(process)
    return snapshot()


def forget(task_id: str) -> dict:
    """Take this video out of the queue, and forget how its last batch ended.

    The batch that is running is not touched: that is `stop`.
    """
    task_id = str(task_id)
    with _LOCK:
        left = [waiting for waiting in _QUEUE if waiting.task_id != task_id]
        taken = len(_QUEUE) - len(left)
        _QUEUE[:] = left
        _ENDED[:] = [ended for ended in _ENDED if ended.task_id != task_id]
        # Waiting for its pictures to be drawn: no longer.
        _AFTER_PICTURES.pop(task_id, None)
        _AFTER_PICTURES_FAILED.pop(task_id, None)
    if taken:
        logger.info(f"task {task_id} left the video scene queue")
    return snapshot()


def _remember_ended(batch: _Batch) -> None:
    """Keep an ended batch another is about to replace. Lock held."""
    _ENDED[:] = [ended for ended in _ENDED if ended.task_id != batch.task_id]
    _ENDED.append(batch)
    del _ENDED[:-ENDED_KEPT]


def _plan_again(batch: _Batch) -> None:
    """Read the scenes of a batch that waited, now that its turn has come.

    Hours may have passed: scenes were edited, unmarked, or the video is being
    rendered. What is made is what is marked now.
    """
    scene_editor._require_idle(batch.task_id)
    params = scene_editor.load_params(batch.task_id)
    scenes = scene_editor._scenes_or_fail(batch.task_id)
    marked = [scene for scene in scenes if scene.get("animate") in MODES]
    if not marked:
        raise SceneError(
            "no scene of this video was still marked when its turn came")
    clips = [_plan_clip(batch.task_id, params, scene, scene["animate"])
             for scene in marked]
    with _LOCK:
        batch.clips = clips


def dismiss() -> dict:
    """Forget a finished batch, so the editor stops showing its result."""
    global _BATCH
    with _LOCK:
        if _BATCH is not None and _BATCH.state != RUNNING:
            _BATCH = None
    return snapshot()


def _end_process(process: Optional[subprocess.Popen]) -> None:
    """End the worker, and whatever it started.

    The whole tree on Windows: a venv's python.exe there is a launcher, so the
    process holding the model is its child, and ``terminate`` on the launcher
    would leave 10 GB of model running.
    """
    if process is None or process.poll() is not None:
        return
    if os.name == "nt":
        subprocess.run(
            ["taskkill", "/F", "/T", "/PID", str(process.pid)],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False,
        )
    else:
        process.terminate()
    try:
        process.wait(timeout=10)
    except subprocess.TimeoutExpired:
        process.kill()


def _free_the_card() -> None:
    """Ask the image server to drop its model.

    Only an image server on this machine: one somewhere else does not share
    this card. A server that is not running, or is not ours and has no
    ``/unload``, needs nothing. One that is busy drawing is a reason to stop.
    """
    base = str(config.app.get("openai_image_base_url", "") or "").strip()
    host = (urlparse(base).hostname or "").lower() if base else ""
    if host in ("127.0.0.1", "localhost", "::1"):
        root = base.rstrip("/")
        if root.endswith("/v1"):
            root = root[: -len("/v1")]
        try:
            answer = requests.post(f"{root}/unload", json={}, timeout=120)
        except requests.RequestException as exc:
            logger.info(f"the image server did not answer an unload ({type(exc).__name__}); "
                        "taking it as not running")
        else:
            if answer.status_code == 503:
                raise SceneError(
                    "the image server is busy and would not give up the graphics "
                    "card; wait for it to finish and start again"
                )
            logger.info(f"asked the image server to unload (status {answer.status_code})")


def _log_path() -> str:
    """Where the worker's own output goes: tracebacks, and what the libraries print."""
    return os.path.join(utils.storage_dir("logs", create=True), "wanvideo.log")


def _work_dir(task_id: str) -> str:
    folder = os.path.join(utils.task_dir(task_id), WORK_DIR)
    os.makedirs(folder, exist_ok=True)
    return folder


def _run(batch: _Batch) -> None:
    global _BATCH
    following: Optional[_Batch] = None
    try:
        if batch.waited:
            _plan_again(batch)
        groups = [
            (mode, clips[at:at + CLIPS_PER_GROUP])
            for mode in MODES
            for clips in [[clip for clip in batch.clips if clip["mode"] == mode]]
            for at in range(0, len(clips), CLIPS_PER_GROUP)
        ]
        batch.groups_left = len(groups)
        _free_the_card()
        for number, (mode, clips) in enumerate(groups):
            if batch.stopping:
                break
            # Before every group, not once: Ollama loads its model again the
            # moment anything asks it a question, and a 10 GB language model
            # beside the video model fills the card. Measured: the clip being
            # decoded then took minutes instead of seconds.
            llm.unload_ollama_model()
            _run_worker(batch, mode, clips, number)
            batch.groups_left = len(groups) - number - 1
    except SceneError as exc:
        batch.error = str(exc)
    except Exception as exc:  # noqa: BLE001 - the window must end either way
        batch.error = f"unexpected error: {exc}"
        logger.exception(f"the video scene batch for task {batch.task_id} broke")
    finally:
        with _LOCK:
            for clip in batch.clips:
                if clip["state"] in (WAITING, RUNNING):
                    clip["state"] = STOPPED if batch.stopping else FAILED
                    if not batch.stopping:
                        clip["error"] = batch.error or "the batch ended before this clip"
            made = sum(1 for clip in batch.clips if clip["state"] == DONE)
            batch.state = STOPPED if batch.stopping else (
                FAILED if batch.error and not made else DONE)
            batch.current = None
            batch.process = None
            batch.finished_at = time.time()
            # The next video takes the card in the same breath, so that no
            # picture can start being drawn in between. However this one
            # ended: stopping a batch stops that video's, not the others'.
            if _QUEUE and _BATCH is batch:
                following = _QUEUE.pop(0)
                _remember_ended(batch)
                following.state = RUNNING
                following.note = "Freeing the graphics card"
                following.started_at = time.time()
                _BATCH = following
        shutil.rmtree(os.path.join(utils.task_dir(batch.task_id), WORK_DIR), ignore_errors=True)
        logger.info(
            f"video scene batch for task {batch.task_id} ended {batch.state}: "
            f"{made} of {len(batch.clips)} made"
        )
        if following is not None:
            logger.success(
                f"starting the queued video scenes of task {following.task_id}")
            threading.Thread(
                target=_run, args=(following,), name="scene-video-batch", daemon=True
            ).start()


def _run_worker(batch: _Batch, mode: str, clips: list[dict], number: int) -> None:
    """One worker process for a few clips of one kind; returns when it has exited."""
    folder = _work_dir(batch.task_id)
    by_id = {clip["id"]: clip for clip in clips}
    for clip in clips:
        clip["raw"] = os.path.join(folder, f"{mode}-{clip['id']}.mp4")
    job = os.path.join(folder, f"job-{number}.json")
    with open(job, "w", encoding="utf-8") as handle:
        json.dump({
            "mode": mode,
            "ffmpeg": utils.get_ffmpeg_binary(),
            "clips": [
                {key: clip[key] for key in
                 ("id", "prompt", "width", "height", "frames", "seed", "image")
                 if key in clip} | {"out": clip["raw"]}
                for clip in clips
            ],
        }, handle)

    log_path = _log_path()
    env = dict(os.environ, PYTHONIOENCODING="utf-8", PYTHONUNBUFFERED="1")
    with _LOCK:
        batch.phase, batch.note = "loading", "Loading the video model"
    fatal = ""
    with open(log_path, "a", encoding="utf-8") as log:
        log.write(f"\n===== {time.strftime('%Y-%m-%d %H:%M:%S')} {mode} x{len(clips)} "
                  f"task {batch.task_id} =====\n")
        log.flush()
        process = subprocess.Popen(
            # It watches this process and ends with it. Its stdin is nothing at
            # all: a worker waiting on a pipe never finishes importing torch.
            [interpreter(), WORKER, job, "--parent-pid", str(os.getpid())],
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=log,
            env=env, text=True, encoding="utf-8", errors="replace",
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        with _LOCK:
            batch.process = process
        try:
            for line in process.stdout:
                event = _parse(line)
                if not event:
                    continue
                kind = event.get("event")
                clip = by_id.get(str(event.get("id") or ""))
                if kind == "loading":
                    with _LOCK:
                        batch.note = str(event.get("what") or batch.note).capitalize()
                elif kind == "clip" and clip:
                    with _LOCK:
                        clip["state"] = RUNNING
                        batch.current, batch.phase = clip, "drawing"
                        # The last visit to a clip is its decode.
                        doing = "Finishing" if clip.get("step", 0) >= STEPS else "Drawing"
                        batch.note = f"{doing} scene {clip['index'] + 1}"
                elif kind == "step" and clip:
                    with _LOCK:
                        clip["step"] = int(event.get("n") or 0)
                elif kind == "clip_done" and clip:
                    _finish_clip(batch, clip)
                elif kind == "clip_failed" and clip:
                    with _LOCK:
                        clip["state"], clip["error"] = FAILED, str(event.get("error") or "failed")
                    logger.warning(f"video scene {clip['index'] + 1} failed: {clip['error']}")
                elif kind == "fatal":
                    fatal = str(event.get("error") or "the video worker failed")
        finally:
            _end_process(process)
            code = process.wait()
    if batch.stopping:
        return
    unfinished = [clip for clip in clips if clip["state"] in (WAITING, RUNNING)]
    if unfinished:
        reason = fatal or (
            f"the video worker stopped unexpectedly (exit code {code}); "
            f"see {log_path}"
        )
        with _LOCK:
            for clip in unfinished:
                clip["state"], clip["error"] = FAILED, reason
        logger.warning(f"video worker for task {batch.task_id}: {reason}")


def _parse(line: str) -> Optional[dict]:
    """One progress line, or None for anything a library printed instead."""
    text = line.strip()
    if not text.startswith("{"):
        return None
    try:
        event = json.loads(text)
    except ValueError:
        return None
    return event if isinstance(event, dict) and event.get("event") else None


def _fit(raw: str, target: str, needed: float, frames: int) -> None:
    """The drawn clip, slowed to cover its scene and brought to 30 fps."""
    _slow(raw, target, max(1.0, (needed + SPARE_SECONDS) / _motion_seconds(frames)))


def _slow(raw: str, target: str, factor: float, start: float = 0.0) -> None:
    """A copy of `raw` from `start` on, `factor` times slower, silent, at 30 fps.

    Motion interpolation rather than repeating frames: 16 fps slowed to cover
    an eight-second scene is 10 fps, which stutters. A build of ffmpeg without
    the filter falls back to repeating frames instead of losing the clip.
    """
    slow = f"setpts={factor:.5f}*PTS,"
    smooth = f"minterpolate=fps={OUT_FPS}:mi_mode=mci:mc_mode=aobmc:me_mode=bidir:vsbmc=1"
    part = target + ".part.mp4"
    last = ""
    seek = ["-ss", f"{start:.3f}"] if start > 0 else []
    # Played faster there are frames to spare, so none need to be invented.
    motions = (smooth, f"fps={OUT_FPS}") if factor > 1.0 else (f"fps={OUT_FPS}",)
    for motion in motions:
        done = subprocess.run(
            [utils.get_ffmpeg_binary(), "-v", "error", "-y", *seek, "-i", raw,
             "-vf", slow + motion,
             "-an", "-c:v", "libx264", "-preset", "medium", "-crf", "16",
             "-pix_fmt", "yuv420p", part],
            stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        if done.returncode == 0 and os.path.isfile(part):
            os.replace(part, target)
            return
        last = done.stderr.decode("utf-8", "replace")[-300:]
    raise SceneError(f"ffmpeg could not prepare the clip: {last}")


# ---------------------------------------------------------------------------
# A clip of the user's own
# ---------------------------------------------------------------------------


def silence(path: str) -> bool:
    """Take the sound off a video file, in place. True when it had any.

    The finished video never carries a clip's own sound, so a clip brought in
    from elsewhere should not carry one into the editor either. The picture is
    copied as it is, not encoded again.
    """
    ffmpeg = utils.get_ffmpeg_binary()
    quiet = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    seen = subprocess.run(
        [ffmpeg, "-hide_banner", "-i", path], stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE, creationflags=quiet,
    ).stderr.decode("utf-8", "replace")
    if "Audio:" not in seen:
        return False
    stem, suffix = os.path.splitext(path)
    part = f"{stem}.silent{suffix}"
    done = subprocess.run(
        [ffmpeg, "-v", "error", "-y", "-i", path, "-map", "0:v:0", "-c", "copy", "-an", part],
        stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, creationflags=quiet,
    )
    if done.returncode != 0 or not os.path.isfile(part):
        try:
            os.remove(part)
        except OSError:
            pass
        logger.warning(
            f"could not take the sound off {os.path.basename(path)}: "
            f"{done.stderr.decode('utf-8', 'replace')[-200:]}")
        return False
    os.replace(part, path)
    return True


def _own_clip(task_id: str, scene: dict) -> str:
    """The scene's video file when it is footage of the user's own, else ""."""
    name = scene_manifest.material_key(scene.get("material"))
    if not name or scene.get("video"):
        return ""
    from app.services import picture_shelf

    if picture_shelf.media_of(name) != "video" or picture_shelf.generated_mode(name):
        return ""
    try:
        return scene_manifest.resolve_material(task_id, name)
    except SceneError:
        return ""


def fit_own_clip(task_id: str, index: Any, *, faster: bool = True) -> dict:
    """Make a clip the user brought in last exactly as long as its scene.

    A clip that is too short is slowed, the treatment a generated clip gets:
    by up to MAX_STRETCH with the frames in between synthesised, so a
    four-second clip can hold a scene of up to eight. A clip that is too long
    is played faster, by up to MAX_SPEED_UP, so all of it is seen instead of
    being cut off where the scene ends; `faster=False` leaves a long clip
    alone, which is what an upload does, since cutting it is a fair default
    and speeding it up is a choice.

    The fitted copy is a new file; the original stays in the scene's history,
    and a second fitting (after the scene's length changes) starts from the
    original again.

    Returns the scene with `fit`: {"changed", "factor", "seconds", "short",
    "cut", "spare"}. `short` is how much of the scene is still uncovered at
    the slowest, `cut` how much of the clip is still lost at the fastest, and
    `spare` how much longer than its scene an untouched clip is.
    """
    scene_editor._require_idle(task_id)
    with scene_editor._editing(task_id):
        scenes = scene_editor._scenes_or_fail(task_id)
        position = scene_editor._scene_at(scenes, index)
        candidate = dict(scenes[position])
    number = position + 1
    current = _own_clip(task_id, candidate)
    if not current:
        raise SceneError(
            f"scene {number} is not a video clip of your own; only an uploaded "
            "or stock clip can be slowed to fit")

    # Start from the original when this is already a slowed copy of it.
    source, start = current, float(scene_manifest.scene_timing(candidate)["trim_start"] or 0)
    fitted = candidate.get("fitted") or {}
    if fitted.get("from"):
        try:
            source, start = scene_manifest.resolve_material(task_id, fitted["from"]), 0.0
        except SceneError:
            pass

    timing = scene_manifest.scene_timing(candidate)
    nothing = {"changed": False, "factor": 1.0, "seconds": 0.0, "short": 0.0,
               "cut": 0.0, "spare": 0.0}
    if timing["duration"] is None:
        # No length of its own: the scene simply lasts as long as the clip.
        return {**candidate, "fit": nothing}
    speed = float(getattr(scene_editor.load_params(task_id), "video_clip_speed", 1.0) or 1.0)
    needed = float(timing["duration"]) * max(speed, 1e-6)
    have = max(0.0, timeline.probe_duration(source) - start)
    if have <= 0.05:
        raise SceneError(f"scene {number}'s clip is too short to slow down")
    # Judged on what the scene plays now, which may already be a fitted copy.
    playing = max(0.0, timeline.probe_duration(current) - float(timing["trim_start"] or 0))
    longer = playing - needed
    if -0.02 <= longer <= FITS_WITHIN or (longer > 0 and not faster):
        return {**candidate, "fit": {
            **nothing, "seconds": round(playing, 3), "spare": round(max(0.0, longer), 3)}}

    factor = min(MAX_STRETCH, max(1.0 / MAX_SPEED_UP, (needed + SPARE_SECONDS) / have))
    if factor < 1.0 and not faster:
        factor = 1.0
    target = os.path.join(
        utils.task_dir(task_id),
        f"fit-{os.path.splitext(os.path.basename(source))[0][:24]}-{int(time.time() * 1000)}.mp4")
    _slow(source, target, factor, start)
    made = timeline.probe_duration(target)

    with scene_editor._editing(task_id):
        scenes = scene_editor._scenes_or_fail(task_id)
        position = scene_editor._locate_scene(
            scenes, position, scene_manifest.scene_id(candidate))
        scene = scenes[position]
        if scene_manifest.material_key(scene.get("material")) != (
                scene_manifest.material_key(current)):
            try:
                os.remove(target)
            except OSError:
                pass
            raise SceneError(f"scene {number} changed while its clip was being slowed")
        scene_manifest.remember_material(scene)
        scene["material"] = target
        scene["kind"] = "video"
        scene["fitted"] = {
            "file": os.path.basename(target), "from": os.path.basename(source)}
        scene.pop("trim_start", None)
        scene["locked"] = True
        scene_manifest.save_scenes(task_id, scenes)
        logger.info(
            f"scene {number} of {task_id}: clip slowed {factor:.2f}x to {made:.2f}s "
            f"for a {needed:.2f}s scene")
        return {**scene, "fit": {
            "changed": True, "factor": round(factor, 3), "seconds": round(made, 3),
            "short": round(max(0.0, needed - made), 3),
            "cut": round(max(0.0, made - needed - FITS_WITHIN), 3), "spare": 0.0}}


def _finish_clip(batch: _Batch, clip: dict) -> None:
    """Fit the clip to its scene and put it on the timeline."""
    try:
        target = os.path.join(
            utils.task_dir(batch.task_id), f"wan-{clip['mode']}-{clip['id']}-{clip['seed']}.mp4")
        with _LOCK:
            batch.note = f"Fitting scene {clip['index'] + 1} to its length"
        _fit(clip["raw"], target, clip["needed"], clip["frames"])
        _place(batch.task_id, clip, target)
    except Exception as exc:  # noqa: BLE001 - one clip must not end the batch
        with _LOCK:
            clip["state"], clip["error"] = FAILED, str(exc)
        logger.warning(f"video scene {clip['index'] + 1} could not be placed: {exc}")
        return
    with _LOCK:
        clip["state"] = DONE
    logger.success(
        f"scene {clip['index'] + 1} of task {batch.task_id} is now a video clip "
        f"({clip['mode']}, {clip['frames']} frames)")


def _place(task_id: str, clip: dict, target: str) -> None:
    """Point the scene at its clip. The picture it replaces goes into its history,
    so "Earlier pictures" puts it back."""
    with scene_editor._editing(task_id):
        scenes = scene_editor._scenes_or_fail(task_id)
        position = scene_editor._locate_scene(scenes, clip["index"], clip["id"])
        scene = scenes[position]
        still = str((scene.get("video") or {}).get("still") or scene.get("material") or "")
        scene_manifest.remember_material(scene)
        scene["material"] = target
        scene["kind"] = scene_manifest.material_kind(target)
        record = {"mode": clip["mode"], "file": os.path.basename(target)}
        if clip["mode"] == "image" and still:
            record["still"] = scene_manifest.material_key(still)
        scene["video"] = record
        scene.pop("animate", None)
        # The in-point belonged to the picture's clip, not to this one.
        scene.pop("trim_start", None)
        # Chosen by hand, like a redrawn picture: batch redraws leave it alone.
        scene["locked"] = True
        scene_manifest.save_scenes(task_id, scenes)
        clip["index"] = position
