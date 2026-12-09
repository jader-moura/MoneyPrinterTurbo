"""Cutout animation: rigging the cast, and the work queued for Blender.

The editor's Rig window calls these (``resource/public/editor/editor-rig.js``).
What is slow and uses the card (the fill, a test, blinks, renders) is queued
in the scene queue as a ``cutout`` job; the rest answers at once.
"""

from typing import Any, Optional

from fastapi import Body, Depends, Path, Request
from pydantic import BaseModel, ConfigDict, Field

from app.controllers import base
from app.controllers.v1.base import new_router
from app.controllers.v1.editor import _endpoint, _handle, _require_task
from app.services import scene_regen_queue
from app.services.cutout import jobs, rig
from app.utils import utils

router = new_router(dependencies=[Depends(base.verify_token)])


class RigPrepareRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    # Propose the cuts again, throwing the ones set by hand away.
    again: bool = False


class RigAdjustRequest(BaseModel):
    """Cuts as polylines and pivots as points, in the picture's pixels."""

    model_config = ConfigDict(extra="forbid")

    cuts: Optional[dict[str, list[list[float]]]] = None
    pivots: Optional[dict[str, list[float]]] = None


class CutoutJobRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    anchor: str = Field(..., min_length=1, max_length=80)
    action: str = Field(..., min_length=1, max_length=40)
    # What the queue calls it: a member's or a scene's name.
    label: str = Field(default="", max_length=80)


@router.get("/tasks/{task_id}/cutout/rig/{member_id}",
            summary="A cast member's rig: cuts, pivots, parts and test")
def get_rig(request: Request, task_id: str = Path(...), member_id: str = Path(..., max_length=40)):
    request_id = base.get_task_id(request)
    _require_task(task_id, request_id)
    return utils.get_response(200, _handle(
        task_id, request_id, lambda: rig.describe(task_id, member_id, _endpoint())))


@router.post("/tasks/{task_id}/cutout/rig/{member_id}/prepare",
             summary="Propose a rig from the member's approved picture")
def prepare_rig(request: Request, body: RigPrepareRequest = Body(default_factory=RigPrepareRequest),
                task_id: str = Path(...), member_id: str = Path(..., max_length=40)):
    request_id = base.get_task_id(request)
    _require_task(task_id, request_id)

    def work() -> Any:
        rig.prepare(task_id, member_id, again=body.again)
        return rig.describe(task_id, member_id, _endpoint())

    return utils.get_response(200, _handle(task_id, request_id, work))


@router.put("/tasks/{task_id}/cutout/rig/{member_id}",
            summary="Save the cuts and pivots set by hand, and split again")
def adjust_rig(request: Request, body: RigAdjustRequest,
               task_id: str = Path(...), member_id: str = Path(..., max_length=40)):
    request_id = base.get_task_id(request)
    _require_task(task_id, request_id)

    def work() -> Any:
        try:
            rig.adjust(task_id, member_id, cuts=body.cuts, pivots=body.pivots)
        except rig.RigError as exc:
            # Saved even when the split fails: the preview says where.
            described = rig.describe(task_id, member_id, _endpoint())
            described["error"] = str(exc)
            return described
        return rig.describe(task_id, member_id, _endpoint())

    return utils.get_response(200, _handle(task_id, request_id, work))


@router.delete("/tasks/{task_id}/cutout/rig/{member_id}/fill",
               summary="Build the parts without the fill")
def forget_fill(request: Request, task_id: str = Path(...), member_id: str = Path(..., max_length=40)):
    request_id = base.get_task_id(request)
    _require_task(task_id, request_id)

    def work() -> Any:
        rig.forget_fill(task_id, member_id)
        return rig.describe(task_id, member_id, _endpoint())

    return utils.get_response(200, _handle(task_id, request_id, work))


@router.post("/tasks/{task_id}/cutout/jobs",
             summary="Queue cutout work: a rig's fill or test, blinks, a render")
def queue_cutout(request: Request, body: CutoutJobRequest, task_id: str = Path(...)):
    request_id = base.get_task_id(request)
    _require_task(task_id, request_id)
    return utils.get_response(200, _handle(task_id, request_id, lambda: scene_regen_queue.enqueue_cutout(
        task_id, body.anchor, body.action, body.label)))


class AnimateAllRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    # Half size, for a quick look at the whole episode.
    preview: bool = False
    # Write every scene's plan again, not only the missing ones.
    replan: bool = False


@router.post("/tasks/{task_id}/cutout/animate",
             summary="Queue a plan and a render for every scene of a cutout video")
def animate_all(request: Request, body: AnimateAllRequest = Body(default_factory=AnimateAllRequest),
                task_id: str = Path(...)):
    from app.services.cutout import episode

    request_id = base.get_task_id(request)
    _require_task(task_id, request_id)
    return utils.get_response(200, _handle(task_id, request_id, lambda: episode.queue_all(
        task_id, preview=body.preview, replan=body.replan)))


@router.get("/tasks/{task_id}/cutout/scenes", summary="Each scene's plan and clip state")
def scene_states(request: Request, task_id: str = Path(...)):
    from app.services.cutout import episode

    request_id = base.get_task_id(request)
    _require_task(task_id, request_id)
    return utils.get_response(200, _handle(task_id, request_id, lambda: {"scenes": episode.status(task_id)}))


@router.get("/cutout/actions", summary="The cutout work that can be queued")
def cutout_actions():
    return utils.get_response(200, {name: label for name, (label, _work) in jobs.ACTIONS.items()})
