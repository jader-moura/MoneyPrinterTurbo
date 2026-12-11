"""The playground's routes: chats that draw pictures (services/playground.py)."""

from typing import List, Optional

from fastapi import Depends, Path, Request
from fastapi.responses import FileResponse
from pydantic import BaseModel, ConfigDict, Field

from app.controllers import base
from app.controllers.v1.base import new_router
from app.models.exception import HttpException
from app.services import playground
from app.utils import utils

router = new_router(dependencies=[Depends(base.verify_token)])


class PlaygroundMessage(BaseModel):
    """One message: what to draw, with what, and from which picture."""

    model_config = ConfigDict(extra="forbid")

    prompt: str = Field(..., max_length=playground.MAX_PROMPT)
    models: List[str] = Field(default_factory=list, max_length=playground.MAX_MODELS)
    style: Optional[str] = Field(default="", max_length=64)
    template: Optional[str] = Field(default="", max_length=4000)
    aspect: Optional[str] = Field(default="16:9", max_length=8)
    #: A picture of this chat to change, by its file name.
    from_picture: Optional[str] = Field(default="", max_length=64)
    #: Or a picture of the user's own, base64.
    upload: Optional[str] = Field(default="", max_length=24_000_000)
    confirm_charge: bool = False


def _fail(request: Request, exc: Exception, status: int = 400):
    request_id = base.get_task_id(request)
    return HttpException(
        task_id=request_id, status_code=status, message=f"{request_id}: {exc}"
    )


@router.get("/playground", summary="What the playground offers, and its chats")
def describe(request: Request):
    base.get_task_id(request)
    return utils.get_response(
        200, {**playground.options(), "chats": playground.chats()}
    )


@router.post("/playground/chats", summary="Start a chat")
def start_chat(request: Request):
    base.get_task_id(request)
    return utils.get_response(200, playground.new_chat())


@router.get("/playground/chats/{chat_id}", summary="A chat and its pictures")
def read_chat(request: Request, chat_id: str = Path(..., max_length=40)):
    try:
        return utils.get_response(200, playground.chat(chat_id))
    except playground.PlaygroundError as exc:
        raise _fail(request, exc, 404) from exc


@router.delete("/playground/chats/{chat_id}", summary="Delete a chat and its pictures")
def remove_chat(request: Request, chat_id: str = Path(..., max_length=40)):
    try:
        playground.delete_chat(chat_id)
    except playground.PlaygroundError as exc:
        raise _fail(request, exc) from exc
    return utils.get_response(200, {"chats": playground.chats()})


@router.post(
    "/playground/chats/{chat_id}/messages",
    summary="Send a message: one picture is drawn per model",
)
def send_message(
    request: Request, body: PlaygroundMessage,
    chat_id: str = Path(..., max_length=40),
):
    try:
        chat = playground.send(
            chat_id, body.prompt, models=body.models, style=body.style or "",
            template=body.template or "", aspect=body.aspect or "16:9",
            from_picture=body.from_picture or "", upload=body.upload or "",
            confirm_charge=body.confirm_charge,
        )
    except playground.PlaygroundError as exc:
        raise _fail(request, exc) from exc
    return utils.get_response(200, chat)


@router.get(
    "/playground/chats/{chat_id}/pictures/{name}",
    summary="One picture of a chat",
)
def read_picture(
    request: Request, chat_id: str = Path(..., max_length=40),
    name: str = Path(..., max_length=64),
):
    try:
        path = playground.picture_file(chat_id, name)
    except playground.PlaygroundError as exc:
        raise _fail(request, exc, 404) from exc
    return FileResponse(path, media_type="image/png",
                        headers={"Cache-Control": "private, max-age=86400"})
