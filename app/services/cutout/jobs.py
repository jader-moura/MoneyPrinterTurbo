"""The cutout work that runs in the scene queue, one job at a time.

Everything here uses the graphics card (the image server or Blender), so it
waits its turn with the pictures, the cast and the narration
(``scene_regen_queue``, kind ``cutout``). A job is an ``action`` on an
``anchor``: a cast member for the rig and the blinks, a scene for a render.

``ACTIONS`` maps an action to (what it says while queued, the function). The
function takes (task_id, anchor) and returns a short note for the queue.
"""

from __future__ import annotations

from typing import Callable

from app.services.scene_manifest import SceneError


def _fill(task_id: str, anchor: str) -> str:
    from app.services.cutout import rig

    rig.fill(task_id, anchor)
    kept = (rig._read(task_id, anchor) or {}).get("fill_kept")
    return f"filled (the edit kept {kept:.0%} of the head and arms)" if kept is not None else "filled"


def _test(task_id: str, anchor: str) -> str:
    from app.services.cutout import rig

    rig.render_test(task_id, anchor)
    return "rig test rendered"


def _blink(task_id: str, anchor: str) -> str:
    from app.services.cutout import blink

    report = blink.make(task_id, anchor)
    changed = report["groups"]["eyes"]["variants"]["closed"]["changed_fraction"]
    return f"eyes closed ({changed:.1%} of the picture changed)"


def _near(task_id: str, anchor: str) -> str:
    from app.services.cutout import places

    return places.draw_near(task_id, anchor)


def _place_test(task_id: str, anchor: str) -> str:
    from app.services.cutout import places

    return places.test_still(task_id, anchor)


def _plan(task_id: str, anchor: str) -> str:
    from app.services.cutout import episode

    return episode.plan_scene(task_id, anchor)


def _backdrop(task_id: str, anchor: str) -> str:
    from app.services.cutout import episode

    return episode.draw_backdrop(task_id, anchor)


def _render(task_id: str, anchor: str) -> str:
    from app.services.cutout import episode

    return episode.render_scene(task_id, anchor)


def _preview(task_id: str, anchor: str) -> str:
    from app.services.cutout import episode

    return episode.render_scene(task_id, anchor, preview=True)


def _pose(pose: str) -> Callable[[str, str], str]:
    def work(task_id: str, anchor: str) -> str:
        from app.services.cutout import poses

        return poses.draw(task_id, anchor, pose)

    return work


ACTIONS: dict[str, tuple[str, Callable[[str, str], str]]] = {
    "pose_lying": ("Drawing them lying asleep", _pose("lying")),
    "pose_sitting": ("Drawing them sitting", _pose("sitting")),
    "pose_kneeling": ("Drawing them kneeling", _pose("kneeling")),
    "plan": ("Writing the scene's plan", _plan),
    "backdrop": ("Drawing the scene's background", _backdrop),
    "render": ("Rendering the scene", _render),
    "preview": ("Rendering a quick preview", _preview),
    "near": ("Drawing the foreground", _near),
    "place_test": ("Background test", _place_test),
    "fill": ("Filling what the head and arms hide", _fill),
    "test": ("Rendering the rig test", _test),
    "blink": ("Drawing the closed eyes", _blink),
}


def register(action: str, label: str, work: Callable[[str, str], str]) -> None:
    ACTIONS[action] = (label, work)


def label(action: str) -> str:
    return ACTIONS.get(action, (action, None))[0]


def run(task_id: str, anchor: str, action: str) -> str:
    if action not in ACTIONS:
        raise SceneError(f"there is no cutout action {action!r}")
    return ACTIONS[action][1](task_id, anchor) or ""
