"""重生成队列：排队出图，用户不用站在那儿等一张画完再点下一张。

为什么需要它
------------
本机出一张图要几分钟（实测 zimage-turbo 约 3 分钟）。在这之前，重生成是一个
同步接口：点下去，那个 HTTP 请求就一直挂到图出来为止，界面上所有改数据的
控件全都禁掉。于是审片时最自然的那个动作——"这张、这张、还有这张都不行，
都重出"——只能一张一张地做，每张之间干等三分钟。

现在点一下只是**排队**：请求立刻返回，用户接着点下一张，或者去改别处的
台词和时长。队列在服务端，所以刷新页面、关掉再打开编辑器，排着的活还在
跑；它不属于某一个浏览器标签页。

一次只出一张
------------
队列是全局 FIFO，一个工作线程。不是为了省事：本机出图服务就一块显卡，
同时塞两张只会两张都变慢；而且 ``regenerate_material`` 是"读清单 → 出图 →
写清单"，两条并发的流程会互相覆盖掉对方写进去的那一段。

错误不汇总
----------
每个任务各自记着自己失败的原因，点名是哪个源怎么失败的，和同步接口返回的
是同一句话。一张失败不影响后面排着的：那是用户另外点的，没有理由跟着一起
没了。

The queue exists because one local image takes minutes, during which the old
synchronous endpoint held the request open and disabled every control. Now a
click only enqueues: the request returns at once and the user can queue the
next picture or edit something else. The queue lives in the server, so it
survives a page reload and is not tied to one browser tab.

One picture at a time, globally: the local image server has a single GPU, and
``regenerate_material`` is a read-modify-write of the scene manifest, so two
concurrent runs would overwrite each other. A failure is recorded per job with
the same named reason the synchronous endpoint gives, and never cancels the
jobs queued behind it.
"""

from __future__ import annotations

import threading
import time
import uuid
from typing import Any, Optional

from loguru import logger

from app.services import cast, scene_editor, scene_manifest
from app.services.scene_manifest import SceneError

QUEUED = "queued"
RUNNING = "running"
DONE = "done"
FAILED = "failed"
CANCELLED = "cancelled"

#: 还排着和正在跑的活永远留着；跑完的只留最近这些，否则一个长期不重启的
#: 进程会把每一次重生成都记到内存里。界面只需要它们来显示"刚完成"和
#: "为什么失败"。
#: Finished jobs are kept only so the UI can show what just completed and why
#: something failed; without a cap a long-lived process would remember every
#: regeneration it ever ran.
_HISTORY_LIMIT = 40


# 两种活。``material`` 是一直都有的那种（出一张图），``prompt`` 是让模型
# 写这一段的提示词。排同一条队、同一个工作线程，所以永远不会同时发生。
MATERIAL = "material"
PROMPT = "prompt"
# One narration line recorded again. In this queue for the same reason: the
# voice loads onto the card the pictures are drawn on, so the two never run
# at the same time. Nothing here is a scene: ``line`` says which line.
NARRATION = "narration"
# The picture of one member of the cast (``cast.draw``), drawn or changed. On
# the card like any picture; not a scene either: ``anchor`` is the member.
CAST = "cast"
# The language model reading the scenes to find the cast (``cast.find``). On
# the card too, as Ollama, the way writing a prompt is.
CAST_FIND = "cast_find"
# Cutout animation work (``app.services.cutout.jobs``): the rig's fill and
# test, blinks, a scene rendered by Blender. The image server or Blender, so
# the card again. ``anchor`` is a member or a scene; ``direction`` the action.
CUTOUT = "cutout"


class _Job:
    """一次重生成。字段都是普通值，方便直接发给界面。"""

    __slots__ = (
        "id",
        "task_id",
        "index",
        "keyword",
        "image_style",
        "image_model",
        "anchor",
        "material",
        "state",
        "error",
        "enqueued_at",
        "started_at",
        "finished_at",
        "from_photo",
        "search",
        "strength",
        "follow",
        "kind",
        "direction",
        "prompt",
        "reference",
        "photo",
        "line",
        "caption",
        "added",
        "voice",
        "count",
    )

    def __init__(
        self,
        task_id: str,
        index: int,
        keyword: str,
        image_style: Optional[str],
        anchor: str,
        material: str = "",
        from_photo: bool = False,
        search: str = "",
        strength: Optional[float] = None,
        follow: str = "",
        kind: str = MATERIAL,
        direction: str = "",
        photo: Any = None,
        image_model: Optional[str] = None,
    ) -> None:
        self.id = uuid.uuid4().hex[:12]
        self.task_id = task_id
        self.index = index
        self.keyword = keyword
        self.image_style = image_style
        # The model this picture is drawn by, with the style's three meanings:
        # None this scene's own, "" the video's, or this one.
        self.image_model = image_model
        # 排队时这一段的身份（``scene_manifest.scene_id``）。队列排着的时候
        # 用户可能删掉、插入或者重排场景，下标就不再指向同一段画面了，所以
        # 执行前按身份把它找回来。见 ``regenerate_material`` 的 ``expect_scene``。
        #
        # 身份而不是素材文件名：还没出图的占位场景根本没有文件，而"先审
        # 提示词再出图"那条流程里排队的几乎全是这种场景。
        self.anchor = anchor
        # 排队时那一段用的素材文件，可能是空的（还没出图）。只用来显示。
        self.material = material
        self.state = QUEUED
        self.error = ""
        self.enqueued_at = time.time()
        self.started_at = 0.0
        self.finished_at = 0.0
        # 这一张要先去找一张真实照片当底子。搜什么由模型写，除非 ``search``
        # 已经写好了。
        self.from_photo = bool(from_photo)
        self.search = str(search or "")
        # 这一张要保留多少照片。None = 用配置里那个。
        self.strength = None if strength is None else float(strength)
        # "outlines" = 同一张图，换成我的画风（只跟照片的轮廓）。
        self.follow = str(follow or "")
        # 这个活是"写提示词"还是"出图"。两种活排同一条队，因为它们抢同一块
        # 显卡：写提示词要让 ollama 把模型装进显存，而出图那边 16 GB 已经被
        # 占着——同时跑就是两边都变慢，或者直接 OOM。
        self.kind = str(kind or MATERIAL)
        self.direction = str(direction or "")
        # 写出来的那句话。出图那种活一直是空的。
        self.prompt = ""
        # 真的找到的那一张（``reference_image.Reference.payload()``）。找到之后
        # 才有，界面拿它显示"搜的是什么词、照片来自哪个网站"。
        self.reference: Optional[dict] = None
        # 用户自己挑的（或者传的）那张照片，已经下载、验过了。有它就不再搜。
        # 不进 ``payload``：那是几 MB 的字节。
        self.photo = photo
        # A narration line: its number, the caption it had when queued (how it
        # is found again), and how much longer the new take turned out.
        self.line: Optional[int] = None
        self.caption = ""
        self.added: Optional[float] = None
        # Another narrator than the video's own, for this line; "" is its own.
        self.voice = ""
        # A cast picture: how many candidates to draw (1 = the picture itself).
        self.count = 1
        if photo is not None:
            self.from_photo = True
            self.reference = photo.payload()

    def payload(self, position: int = 0) -> dict:
        now = time.time()
        if self.state == RUNNING:
            elapsed = now - self.started_at
        elif self.finished_at:
            elapsed = self.finished_at - self.started_at
        else:
            elapsed = 0.0
        return {
            "voice": self.voice,
            "count": self.count,
            "id": self.id,
            "task_id": self.task_id,
            "index": self.index,
            "keyword": self.keyword,
            # ``None`` 和 "" 在重生成里不是一回事（沿用这一段上次挑的风格 /
            # 回到任务的风格），所以这里原样带出去，不要折成空字符串。
            "image_style": self.image_style,
            "image_model": self.image_model,
            # 这个活在重出哪一段的身份。界面拿它去现在的时间线上把那一段
            # 找回来,而不是拿下标去数。
            # The identity of the scene being redrawn, which the UI resolves
            # against the current timeline instead of counting positions.
            "scene_id": self.anchor,
            "material": self.material,
            "state": self.state,
            "error": self.error,
            # 排在第几个，1 表示下一个就是它。跑着的和跑完的是 0。
            "position": position,
            "elapsed": round(max(elapsed, 0.0), 2),
            "waited": round(max((self.started_at or now) - self.enqueued_at, 0.0), 2),
            # 照着照片画的那条路：界面要能显示"在搜什么"和"照的是哪张"。
            # 搜图加下载只要几秒，但那几秒里界面上得有话说。
            "from_photo": self.from_photo,
            "search": self.search,
            "strength": self.strength,
            "follow": self.follow,
            "kind": self.kind,
            "direction": self.direction,
            "prompt": self.prompt,
            "reference": self.reference,
            "line": self.line,
            "added": self.added,
        }


_LOCK = threading.Lock()
_READY = threading.Condition(_LOCK)
_QUEUE: list[_Job] = []
_HISTORY: list[_Job] = []
_RUNNING: Optional[_Job] = None
_WORKER: Optional[threading.Thread] = None


def _ensure_worker() -> None:
    """按需起那一个工作线程。``_LOCK`` 必须已经拿在手里。

    守护线程：进程退出时不该被一张还没出完的图拖住，排着的活本来就只活在
    内存里。
    """
    global _WORKER
    if _WORKER is not None and _WORKER.is_alive():
        return
    _WORKER = threading.Thread(
        target=_work, name="scene-regen-queue", daemon=True
    )
    _WORKER.start()


def enqueue(
    task_id: str,
    index: Any,
    *,
    keyword: Optional[str] = None,
    image_style: Optional[str] = None,
    from_photo: bool = False,
    search: str = "",
    strength: Optional[float] = None,
    photo: Any = None,
    follow: str = "",
    image_model: Optional[str] = None,
) -> dict:
    """把一次重生成排进队列，立刻返回。

    排得进去之前先把该报的错报掉：任务在渲染、下标越界、这个素材源不按
    关键词出图、风格 id 不认识——这些都是改请求才能解决的问题,等三分钟
    之后再说毫无意义,而且用户会以为是出图失败。真正可能慢的只有出图本身。

    Validation that a different request would fix -- a busy task, an index out
    of range, a source that does not generate from keywords, an unknown style
    id -- happens here, synchronously, so the caller is told now instead of
    minutes later as if the generator had failed.
    """
    job = _material_job(
        task_id,
        index,
        keyword=keyword,
        image_style=image_style,
        from_photo=from_photo,
        search=search,
        strength=strength,
        photo=photo,
        follow=follow,
        image_model=image_model,
    )
    with _LOCK:
        _QUEUE.append(job)
        position = len(_QUEUE)
        _ensure_worker()
        _READY.notify()
    logger.info(
        f"queued a regeneration of scene {job.index} of task {task_id} "
        f"with keyword {job.keyword!r} (position {position})"
    )
    return job.payload(position)


def _material_job(
    task_id: str,
    index: Any,
    *,
    keyword: Optional[str] = None,
    image_style: Optional[str] = None,
    from_photo: bool = False,
    search: str = "",
    strength: Optional[float] = None,
    photo: Any = None,
    follow: str = "",
    image_model: Optional[str] = None,
) -> _Job:
    """一个出图的活，验过的。入队由调用方做——写提示词那条路要把"入队"和
    "这个活完成了"放进同一次加锁里。"""
    plan = scene_editor.check_regenerate(
        task_id, index, keyword=keyword, image_style=image_style,
        # A photo used as it is draws nothing.
        drawing=str(follow or "") != scene_editor.AS_IT_IS,
        # Drawn from a photo, a scene is not drawn with the cast's pictures.
        with_cast=not (from_photo or photo is not None or follow),
    )
    return _Job(
        task_id=task_id,
        index=plan["index"],
        keyword=plan["keyword"],
        image_style=image_style,
        anchor=plan["scene_id"],
        material=plan["material"],
        from_photo=from_photo,
        search=search,
        strength=strength,
        photo=photo,
        follow=follow,
        image_model=image_model,
    )


def enqueue_prompt(
    task_id: str,
    index: Any,
    *,
    direction: str = "",
    current: str = "",
    image_style: Optional[str] = None,
    image_model: Optional[str] = None,
) -> dict:
    """把"写这一段的提示词"排进队列。

    为什么要排队：写提示词是本机那个语言模型干的活，而出图是本机那块显卡
    干的活——同一块。一边在出图、一边让 ollama 把 14B 装进显存，轻则两边
    都慢，重则谁都装不下。排成一条就不会撞上。

    写完之后这一段会**接着**排一个出图的活：写提示词几乎永远是为了换一张
    图，而那张图同样不能和别的出图撞车。两个活分开排，所以队列上看得见
    "在写词"和"在出图"是两件事，各有各的进度。

    ``current`` 留空就是"重新想一条"，给了就是"把这条写好"——和那两个按钮
    是同一件事的两头。
    """
    # 下标和任务状态先验掉。排得进去再说"这一段不存在"毫无意义。
    # Writing a prompt loads the language model onto the card a video batch
    # is using, so it is refused for as long as one runs.
    from app.services import scene_video

    scene_video.refuse_while_running()
    scenes = scene_manifest.load(task_id)["scenes"]
    position_in_list = scene_editor._scene_at(scenes, index)
    scene = scenes[position_in_list]
    job = _Job(
        task_id=task_id,
        index=position_in_list,
        keyword=str(current or ""),
        image_style=image_style,
        anchor=scene_manifest.scene_id(scene),
        material=str(scene.get("material") or ""),
        kind=PROMPT,
        direction=str(direction or ""),
        image_model=image_model,
    )
    with _LOCK:
        _QUEUE.append(job)
        position = len(_QUEUE)
        _ensure_worker()
        _READY.notify()
    logger.info(
        f"queued a prompt for scene {job.index} of task {task_id} "
        f"(position {position})"
    )
    return job.payload(position)


def enqueue_retake(task_id: str, index: Any, voice: str = "") -> dict:
    """Queue one narration line to be recorded again. Returns at once.
    ``voice`` is another narrator to say it; left out, the video's own.

    Behind the pictures already waiting, and ahead of the ones queued after
    it: one worker does them all, so a line is never recorded while a picture
    is drawn, and video scenes do not start while anything waits here.
    """
    from app.services import narration_retake

    voice = str(voice or "").strip()
    if len(voice) > 300:
        raise SceneError("that is not the name of a voice")
    found = narration_retake.check(task_id, index, voice)
    job = _Job(
        task_id=task_id,
        index=found["index"],
        keyword=found["text"],
        image_style=None,
        anchor="",
        kind=NARRATION,
    )
    job.line = found["index"]
    job.caption = found["caption"]
    job.voice = voice
    with _LOCK:
        waiting = list(_QUEUE) + ([_RUNNING] if _RUNNING is not None else [])
        if any(one.kind == NARRATION and one.task_id == task_id
               and one.caption == job.caption and one.line == job.line
               for one in waiting):
            raise SceneError(
                f"narration line {job.line + 1} is already waiting to be recorded again")
        _QUEUE.append(job)
        position = len(_QUEUE)
        _ensure_worker()
        _READY.notify()
    logger.info(
        f"queued narration line {job.line + 1} of task {task_id} to be "
        f"recorded again (position {position})"
    )
    return job.payload(position)


def enqueue_retakes(task_id: str, lines: Any = None, voice: str = "") -> dict:
    """Queue several narration lines to be recorded again, in their order:
    the ones named, or with none named every line of the narration. ``voice``
    is another narrator to say them.

    A line already waiting is passed over, not an error: asking for "all of
    them" twice must not fail on the first. Returns
    ``{"queued": [line numbers], "waiting": [line numbers already queued]}``.
    """
    from app.services import narration_retake

    every = narration_retake.lines(task_id)
    if lines in (None, []):
        wanted = every
    else:
        try:
            wanted = sorted({int(line) for line in lines})
        except (TypeError, ValueError) as exc:
            raise SceneError("the lines are whole numbers, counted from 0") from exc
        missing = [line for line in wanted if line not in every]
        if missing:
            raise SceneError(
                f"there is no narration line {missing[0] + 1} to record; this "
                f"video has {len(every)}")
    if not wanted:
        raise SceneError("this narration has no lines to record")
    queued, waiting = [], []
    for line in wanted:
        try:
            enqueue_retake(task_id, line, voice)
            queued.append(line)
        except SceneError as exc:
            if "already waiting" not in str(exc):
                raise
            waiting.append(line)
    return {"queued": queued, "waiting": waiting}


def _waiting_or_running(task_id: str, kind: str, anchor: str = "") -> bool:
    """``_LOCK`` must be held."""
    jobs = list(_QUEUE) + ([_RUNNING] if _RUNNING is not None else [])
    return any(
        job.task_id == task_id and job.kind == kind
        and (not anchor or job.anchor == anchor)
        for job in jobs
    )


def enqueue_cast(task_id: str, member_id: Any, instruction: str = "", count: Any = 1) -> dict:
    """Queue a cast member's picture: drawn from its description, or, with an
    ``instruction``, changed from the picture it has; or ``count`` candidates
    to choose from. Returns at once."""
    asked = cast.check_draw(task_id, member_id, instruction, count)
    job = _Job(
        task_id=task_id,
        index=-1,
        keyword=asked["name"],
        image_style=None,
        anchor=asked["id"],
        material=asked["file"],
        kind=CAST,
        direction=asked["instruction"],
    )
    job.count = asked["count"]
    with _LOCK:
        if _waiting_or_running(task_id, CAST, asked["id"]):
            raise SceneError(f"the picture of {asked['name']} is already being drawn")
        _QUEUE.append(job)
        position = len(_QUEUE)
        _ensure_worker()
        _READY.notify()
    logger.info(
        f"queued the picture of {asked['name']} for the cast of {task_id} "
        f"(position {position})"
    )
    return job.payload(position)


def enqueue_cast_find(task_id: str) -> dict:
    """Queue the language model reading this video's scenes for its cast."""
    from app.services import scene_video

    scene_video.refuse_while_running()
    scene_editor._require_idle(task_id)
    if not scene_manifest.load(task_id)["scenes"]:
        raise SceneError("this video has no scenes yet")
    job = _Job(
        task_id=task_id, index=-1, keyword="", image_style=None, anchor="",
        kind=CAST_FIND,
    )
    with _LOCK:
        if _waiting_or_running(task_id, CAST_FIND):
            raise SceneError("the cast of this video is already being looked for")
        if _waiting_or_running(task_id, CAST):
            raise SceneError(
                "wait for the cast's pictures to be drawn: finding the cast again "
                "replaces them")
        _QUEUE.append(job)
        position = len(_QUEUE)
        _ensure_worker()
        _READY.notify()
    logger.info(f"queued finding the cast of {task_id} (position {position})")
    return job.payload(position)


def enqueue_pending(task_id: str, image_model: str | None = None) -> dict:
    """把还没出图的那几段一次全排进队列——用户在提示词那一屏点的"开画"。

    一段一个活，不是一个大活：出图本来就是一张一张的，拆开排队用户才能
    看到"第几张在画"、才能单独撤掉其中一张，而且中间某一张失败不会把后面
    排着的全带走。队列只有一个工作线程，所以仍然是一张一张地画。

    先全部通过 ``check_regenerate`` 的校验再真正入队：提示词空着、风格 id
    不认识这类错误要在点下去的那一刻就说清楚，而不是排到第 80 张才冒出来。
    一个不合格就整批不排——排一半更难收拾。

    One job per scene rather than one big job: drawing is per-picture anyway,
    and splitting it is what gives per-picture progress, per-picture cancel,
    and a failure that does not take the rest down. Everything is validated
    before anything is queued, so an empty prompt is reported on the click
    rather than eighty pictures later.

    ``image_model``, when given, becomes the video's model before anything is
    queued (``scene_editor.set_video_image_model``): the rest is drawn with
    another model when the first stops halfway.
    """
    scenes = scene_manifest.load(task_id)["scenes"]
    waiting = scene_manifest.pending_scenes(scenes)
    if not waiting:
        raise SceneError("every scene in this task already has a picture")
    if str(image_model or "").strip():
        scene_editor.set_video_image_model(task_id, image_model)
    # The cast first: every member drawn and approved, then the scenes. Drawn
    # before, the scenes that show them would each be drawn with a picture
    # nobody has said yes to.
    cast.require_approved(task_id)
    with _LOCK:
        if _waiting_or_running(task_id, CAST) or _waiting_or_running(task_id, CAST_FIND):
            raise SceneError(
                "the cast is still being drawn or looked for; approve it when it "
                "is done, then draw the pictures")

    # 已经排着的不要再排一遍：用户点两下"开画"不该把每一张画两次。
    with _LOCK:
        busy = {job.anchor for job in _QUEUE if job.kind != NARRATION}
        if _RUNNING is not None and _RUNNING.task_id == task_id:
            busy.add(_RUNNING.anchor)

    todo = [
        scene for scene in waiting
        if scene_manifest.scene_id(scene) not in busy
    ]
    if not todo:
        raise SceneError(
            "every picture still missing from this task is already queued"
        )

    # 开画之前定过照片的那几段照着各自那张照片画，其余的照提示词画。
    picks = scene_editor.photo_picks_for_drawing(task_id)
    plans = [
        scene_editor.check_regenerate(
            task_id, scene["index"],
            with_cast=scene_manifest.scene_id(scene) not in picks,
        )
        for scene in todo
    ]
    with_cast = {
        scene_manifest.scene_id(scene) for scene in todo if cast.scene_cast(scene)
    }
    jobs = [
        _Job(
            task_id=task_id,
            index=plan["index"],
            keyword=plan["keyword"],
            image_style=None,
            anchor=plan["scene_id"],
            material=plan["material"],
            **picks.get(plan["scene_id"], {}),
        )
        for plan in plans
    ]
    # 照片的排前面，用改图模型的那几张又排在最前：换一次模型要一分钟，
    # 同一种画法挨在一起就只换一次。同一组里还是时间线的顺序。
    # Photos used as they are go first of all: they take a second each. The
    # scenes drawn with the cast go after the plain ones, together: they are
    # drawn by another model, and loading it takes minutes.
    jobs.sort(key=lambda job: (
        -1 if job.follow == scene_editor.AS_IT_IS
        else 0 if job.follow else 1 if job.from_photo else 2,
        job.anchor in with_cast and not job.from_photo,
    ))

    queued = []
    with _LOCK:
        for job in jobs:
            _QUEUE.append(job)
            queued.append(job)
        _ensure_worker()
        _READY.notify_all()

    logger.success(
        f"queued {len(queued)} picture(s) to draw for task {task_id}"
    )
    return {
        "queued": len(queued),
        "from_photos": sum(1 for job in queued if job.from_photo),
        "jobs": [job.payload() for job in queued],
        **snapshot(task_id),
    }


def _scene_positions(task_id: str) -> dict[str, int]:
    """``{素材文件: 现在是第几段}``，用来把队列里的活对回时间线。

    读不出清单就返回空字典：队列快照是界面用的辅助信息，一次读盘失败不该
    让"还剩几张在排队"这件事也问不出来。
    """
    try:
        scenes = scene_manifest.load(task_id)["scenes"]
    except Exception as exc:  # pragma: no cover - 清单读不出时降级
        logger.debug(f"cannot resolve queue positions for {task_id}: {exc}")
        return {}
    found: dict[str, int] = {}
    for scene in scenes:
        material = str(scene.get("material") or "")
        # 同一个文件被两段共用时认第一段：那两段本来就是同一张图。
        key = scene_manifest.scene_id(scene)
        if key and key not in found:
            found[key] = int(scene.get("index", 0))
    return found


def material_key(path: Any) -> str:
    """素材的身份：只认文件名那一截。

    同一个文件在两处写法不同——清单和队列记的是整条路径，时间线接口发给
    界面的是文件名。两边要能对上，就都退到文件名为止。界面那边有一份一样
    的（``editor.js`` 的 ``materialKey``）。
    """
    text = str(path or "")
    cut = max(text.rfind("/"), text.rfind("\\"))
    return text[cut + 1:] if cut >= 0 else text


def snapshot(task_id: str = "") -> dict:
    """这个任务的队列现状。不给 ``task_id`` 就是全部任务的。

    界面靠它画"排着 3 张、正在出第 2 段"和失败原因，所以跑完的也要带上，
    不然一次失败会一声不响地消失。
    """
    with _LOCK:
        running = _RUNNING
        queued = list(_QUEUE)
        history = list(_HISTORY)

    def mine(job: _Job) -> bool:
        return not task_id or job.task_id == task_id

    # 每个活现在落在第几段，按素材文件现算，而不是用排队时记下的下标。
    #
    # 排着的时候用户完全可以去拖动画面。下标一旦不再指向同一张图，界面就会
    # 把"正在重出"标在另一段上——那一段用户根本没点过，看起来就是程序自己
    # 在乱改别的画面。执行那边早就是按文件认的（见 ``_locate_scene``），所以
    # 真正写回去的位置一直是对的，错的只有显示。这里把显示也拉回同一个口径。
    #
    # Where each job sits *now*, resolved by material file rather than by the
    # index recorded when it was queued. Pictures can be dragged while a job
    # waits, and a stale index puts "being redrawn" on a scene the user never
    # touched. The worker has always resolved by file (see ``_locate_scene``),
    # so only the display was wrong; this brings it onto the same footing.
    where = _scene_positions(task_id) if task_id else {}

    def payload_of(job: _Job, position: int = 0) -> dict:
        data = job.payload(position)
        data["scene"] = where.get(job.anchor) if where else None
        return data

    jobs = [payload_of(job) for job in history if mine(job)]
    if running is not None and mine(running):
        jobs.append(payload_of(running))
    jobs.extend(
        payload_of(job, position)
        for position, job in enumerate(queued, 1)
        if mine(job)
    )
    waiting = sum(1 for job in queued if mine(job))
    running_payload = (
        running.payload() if running is not None and mine(running) else None
    )
    return {
        "jobs": jobs,
        "waiting": waiting,
        "running": running_payload,
        # 界面用这一个值决定要不要继续轮询。
        "busy": bool(waiting or running_payload),
    }


def refuse_while_busy(what: str) -> None:
    """Raises while anything waits or runs here, for any video. ``what`` is
    the thing that cannot start, said in the refusal."""
    with _LOCK:
        jobs = list(_QUEUE) + ([_RUNNING] if _RUNNING is not None else [])
    if not jobs:
        return
    lines = sum(1 for job in jobs if job.kind == NARRATION)
    parts = []
    if len(jobs) - lines:
        parts.append(f"{len(jobs) - lines} picture(s) are still being drawn")
    if lines:
        parts.append(f"{lines} narration line(s) are still being recorded")
    raise scene_editor.SceneBusyError(
        " and ".join(parts) + f"; wait for the queue to finish before {what}")


def cancel(job_id: str) -> dict:
    """撤掉一个还排着的活。

    已经在出图的那一张撤不掉——出图是一次没法中断的外部调用，谎称撤掉了
    只会让用户看着它继续跑。
    """
    wanted = str(job_id or "").strip()
    with _LOCK:
        if _RUNNING is not None and _RUNNING.id == wanted:
            raise SceneError(
                f"job {wanted} is already generating and cannot be cancelled; "
                "it will finish on its own"
            )
        for position, job in enumerate(_QUEUE):
            if job.id == wanted:
                _QUEUE.pop(position)
                job.state = CANCELLED
                job.finished_at = time.time()
                _remember(job)
                logger.info(f"cancelled queued regeneration {wanted}")
                return job.payload()
    raise SceneError(f"no queued regeneration with id {wanted!r}")


#: How long deleting a video waits for the one picture that is being drawn for
#: it right now. A picture takes about a minute and cannot be interrupted.
ABANDON_WAIT_SECONDS = 180.0


def abandon(task_id: str, wait: Optional[float] = None) -> int:
    """Takes a video out of the queue for good, because it is being deleted.

    Returns how many waiting jobs were dropped. Nobody wants the pictures of
    a video they are deleting, so asking them to cancel each one first (or to
    wait for all of them) only stands in the way.

    The one job that is running cannot be interrupted, and it writes into the
    video's folder, so this waits for it; whatever it queues behind itself is
    dropped too. Raises ``SceneBusyError`` when it is still running after
    ``wait`` seconds; the waiting jobs stay dropped.
    """
    name = str(task_id or "").strip()
    limit = ABANDON_WAIT_SECONDS if wait is None else wait
    deadline = time.monotonic() + max(0.0, limit)
    dropped = 0
    while True:
        with _LOCK:
            mine = [job for job in _QUEUE if job.task_id == name]
            for job in mine:
                _QUEUE.remove(job)
                job.state = CANCELLED
                job.finished_at = time.time()
                _remember(job)
            dropped += len(mine)
            running = _RUNNING is not None and _RUNNING.task_id == name
        if not running:
            if dropped:
                logger.info(f"dropped {dropped} queued job(s) of deleted video {name}")
            return dropped
        if time.monotonic() >= deadline:
            raise scene_editor.SceneBusyError(
                "one picture of this video is being drawn right now and cannot "
                "be interrupted; the ones that were waiting are cancelled. Try "
                "again in a moment"
            )
        time.sleep(0.25)


def dismiss(task_id: str = "") -> int:
    """把跑完的记录清掉，返回清掉了几条。排着的和正在跑的不动。"""
    with _LOCK:
        keep = [
            job
            for job in _HISTORY
            if task_id and job.task_id != task_id
        ]
        removed = len(_HISTORY) - len(keep)
        _HISTORY[:] = keep
    return removed


def _remember(job: _Job) -> None:
    """记下一个跑完的活。``_LOCK`` 必须已经拿在手里。"""
    _HISTORY.append(job)
    if len(_HISTORY) > _HISTORY_LIMIT:
        del _HISTORY[: len(_HISTORY) - _HISTORY_LIMIT]


def _take() -> Optional[_Job]:
    """等到有活可干，把它标成正在跑。没有就一直等。"""
    global _RUNNING
    with _READY:
        while not _QUEUE:
            _READY.wait()
        job = _QUEUE.pop(0)
        job.state = RUNNING
        job.started_at = time.time()
        _RUNNING = job
        return job


def _work() -> None:
    while True:
        job = _take()
        if job is None:  # pragma: no cover - _take 只在有活时返回
            continue
        _run(job)


def _run(job: _Job) -> None:
    if job.kind == PROMPT:
        _run_prompt(job)
        return
    if job.kind == NARRATION:
        _run_narration(job)
        return
    if job.kind in (CAST, CAST_FIND):
        _run_cast(job)
        return
    if job.kind == CUTOUT:
        _run_cutout(job)
        return
    _run_material(job)


def _run_cast(job: _Job) -> None:
    """A cast member's picture, or the cast found. Errors are kept on the job
    in the words ``cast`` gives them, like every other job's."""
    global _RUNNING
    try:
        if job.kind == CAST_FIND:
            found = cast.find(job.task_id)
            names = [one["name"] for one in found["members"]]
            job.prompt = (
                f"{len(names)} found: {', '.join(names)}" if names
                else "nobody and nothing comes back in several scenes"
            )
        else:
            member = cast.draw(job.task_id, job.anchor, job.direction, job.count)
            job.material = (member["candidates"] or [""])[0] if job.count > 1 else member["file"]
    except SceneError as exc:
        job.state = FAILED
        job.error = str(exc)
        logger.warning(f"queued {job.kind} job for task {job.task_id} failed: {exc}")
    except Exception as exc:  # noqa: BLE001 - the worker must outlive one bad job
        job.state = FAILED
        job.error = f"unexpected error: {exc}"
        logger.exception(f"queued {job.kind} job for task {job.task_id} hit an unexpected error")
    else:
        job.state = DONE
    finally:
        job.finished_at = time.time()
        with _LOCK:
            _RUNNING = None
            _remember(job)


def enqueue_cutout(task_id: str, anchor: Any, action: str, keyword: str = "") -> dict:
    """Queue one piece of cutout work (``cutout.jobs.ACTIONS``). Returns at once."""
    from app.services.cutout import jobs

    anchor = str(anchor or "").strip()
    if action not in jobs.ACTIONS:
        raise SceneError(f"there is no cutout action {action!r}")
    if not anchor:
        raise SceneError("say what the cutout work is for")
    scene_editor._require_idle(task_id)
    job = _Job(task_id=task_id, index=-1, keyword=keyword or anchor, image_style=None,
               anchor=anchor, kind=CUTOUT, direction=action)
    with _LOCK:
        busy = [one for one in list(_QUEUE) + ([_RUNNING] if _RUNNING is not None else [])
                if one.task_id == task_id and one.kind == CUTOUT and one.anchor == anchor
                and one.direction == action]
        if busy:
            raise SceneError(f"{jobs.label(action).lower()} is already queued for {keyword or anchor}")
        _QUEUE.append(job)
        position = len(_QUEUE)
        _ensure_worker()
        _READY.notify()
    logger.info(f"queued cutout {action} for {anchor} of {task_id} (position {position})")
    return job.payload(position)


def _run_cutout(job: _Job) -> None:
    """Cutout work; its note is kept as the job's prompt, a failure in its words."""
    global _RUNNING
    from app.services.cutout import jobs

    try:
        job.prompt = jobs.run(job.task_id, job.anchor, job.direction)
    except SceneError as exc:
        job.state = FAILED
        job.error = str(exc)
        logger.warning(f"cutout {job.direction} for task {job.task_id} failed: {exc}")
    except Exception as exc:  # noqa: BLE001 - the worker must outlive one bad job
        job.state = FAILED
        job.error = f"unexpected error: {exc}"
        logger.exception(f"cutout {job.direction} for task {job.task_id} hit an unexpected error")
    else:
        job.state = DONE
    finally:
        job.finished_at = time.time()
        with _LOCK:
            _RUNNING = None
            _remember(job)


def _run_narration(job: _Job) -> None:
    """Record the line again. It is found by its caption first: a line
    deleted while this one waited has moved its number."""
    global _RUNNING
    from app.services import narration_retake

    try:
        job.line = job.index = narration_retake.where(job.task_id, job.line, job.caption)
        made = narration_retake.retake(
            job.task_id, job.line, wait=True, voice_name=job.voice)
        job.added = float(made.get("added") or 0.0)
    except SceneError as exc:
        job.state = FAILED
        job.error = str(exc)
        logger.warning(
            f"queued retake of narration line {job.index + 1} of task "
            f"{job.task_id} failed: {exc}"
        )
    except Exception as exc:  # noqa: BLE001 - the worker must outlive one bad job
        job.state = FAILED
        job.error = f"unexpected error: {exc}"
        logger.exception(
            f"queued retake of narration line {job.index + 1} of task "
            f"{job.task_id} hit an unexpected error"
        )
    else:
        job.state = DONE
    finally:
        job.finished_at = time.time()
        with _LOCK:
            _RUNNING = None
            _remember(job)


def _run_prompt(job: _Job) -> None:
    """写这一段的提示词，存下来，然后把出图排在后面。

    存盘在这里做，不在界面那边：这个活跑的时候那个页面可能已经关了，而写
    好的提示词不该跟着没了。
    """
    global _RUNNING
    follow_up = None
    try:
        written = scene_editor.suggest_image_prompt(
            job.task_id,
            job.index,
            direction=job.direction,
            current=job.keyword,
            # 框里那条没递过来就是"Suggest another"：从这一句旁白重新想，
            # 不照着存着的那条改。
            fresh=not str(job.keyword or "").strip(),
        )
        scene_editor.update_scene(job.task_id, job.index, keyword=written)
        job.prompt = written
        job.keyword = written
    except SceneError as exc:
        job.state = FAILED
        job.error = str(exc)
        logger.warning(
            f"queued prompt for scene {job.index} of task {job.task_id} "
            f"failed: {exc}"
        )
    except Exception as exc:  # noqa: BLE001 - 工作线程不能因为一次意外就死掉
        job.state = FAILED
        job.error = f"unexpected error: {exc}"
        logger.exception(
            f"queued prompt for scene {job.index} of task {job.task_id} "
            f"hit an unexpected error"
        )
    else:
        job.state = DONE
        logger.success(
            f"wrote the prompt for scene {job.index} of task {job.task_id}"
        )
        # 写失败了就不排出图：凭旧提示词出一张图不是用户要的东西。
        try:
            follow_up = _material_job(
                job.task_id,
                job.index,
                keyword=job.prompt,
                image_style=job.image_style,
                image_model=job.image_model,
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                f"wrote the prompt for scene {job.index} of task {job.task_id} "
                f"but could not queue the picture: {exc}"
            )
    finally:
        job.finished_at = time.time()
        # "这个活完事了"和"接着排那张图"在同一次加锁里完成。分开做的话中间
        # 有一瞬队列是空的而马上又不空——看的人会以为活干完了，而测试里那一
        # 瞬正好够把下一个用例的队列搅乱。
        with _LOCK:
            _RUNNING = None
            _remember(job)
            if follow_up is not None:
                _QUEUE.append(follow_up)
                _ensure_worker()
                _READY.notify()


def _run_material(job: _Job) -> None:
    global _RUNNING
    try:
        reference = None
        if job.photo is not None:
            # 用户已经挑好了：就是这一张，不再搜、不换别的。
            reference = job.photo
        elif job.from_photo:
            # 找照片放在出图之前，而且在同一个活里：找不到就不该出图——凭空
            # 画一张交给用户，而他按的按钮是"照一张照片画"。
            #
            # 找到的那一张记在活上，界面马上就能显示"搜的是什么、来自哪里"，
            # 不用等三分钟的出图结束。
            reference = scene_editor.find_reference_photo(
                job.task_id, job.index, search=job.search, keyword=job.keyword
            )
            job.reference = reference.payload()
            if not job.search:
                job.search = reference.query
        scene = scene_editor.regenerate_material(
            job.task_id,
            job.index,
            keyword=job.keyword,
            image_style=job.image_style,
            image_model=job.image_model,
            expect_scene=job.anchor,
            reference=reference,
            strength=job.strength,
            follow=job.follow,
        )
    except SceneError as exc:
        # 场景层的错误本来就是给人看的（哪个源失败了、下标越界多少），
        # 照原样留着。
        job.state = FAILED
        job.error = str(exc)
        logger.warning(
            f"queued regeneration of scene {job.index} of task {job.task_id} "
            f"failed: {exc}"
        )
    except Exception as exc:  # noqa: BLE001 - 工作线程不能因为一次意外就死掉
        # 这个线程挂掉的话，后面排着的活会永远停在"排队中"，而界面上看起来
        # 只是很慢。所以什么都接住，记下来，接着干下一个。
        job.state = FAILED
        job.error = f"unexpected error: {exc}"
        logger.exception(
            f"queued regeneration of scene {job.index} of task {job.task_id} "
            f"hit an unexpected error"
        )
    else:
        job.state = DONE
        # 执行时下标可能已经变了（队列排着的时候用户删了前面的某一段），
        # 界面要显示的是真正换掉的那一段。
        try:
            job.index = int(scene.get("index", job.index))
        except (TypeError, ValueError):
            pass
        # 锚点跟着换到新文件上。换完之后旧文件已经不在时间线上了，还拿它去
        # 找那一段就会找不到——而"刚刚重出好的是哪一张"正是用户这时候最想
        # 一眼看到的。
        # The anchor moves to the new file: the old one is no longer in the
        # timeline, and "which picture did that job just finish" is exactly
        # what the user looks for at that moment.
        job.material = str(scene.get("material") or "")
        logger.success(
            f"queued regeneration finished for scene {job.index} "
            f"of task {job.task_id}"
        )
    finally:
        job.finished_at = time.time()
        with _LOCK:
            _RUNNING = None
            _remember(job)


def _reset_for_tests() -> None:
    """只给测试用：清空队列和历史。

    工作线程不停——它是守护线程，而且停一个线程比重新起一个更容易留下
    半个状态。测试之间要隔离的是队列内容，不是那个线程。
    """
    global _RUNNING
    with _LOCK:
        _QUEUE.clear()
        _HISTORY.clear()
        _RUNNING = None
