"""时间线编辑：把审片后的场景清单翻译成渲染器要的显式剪辑表。

Why this module exists
----------------------
``combine_videos`` 原本自己决定每段画面多长：按旁白总时长和 ``max_clip_duration``
把素材切成等长片段，不够就循环、多了就丢掉。那套逻辑对"一键出片"是对的,但
时间线上用户明确拖了入点出点,就必须照他拖的渲染。

这里只负责"把场景清单算成一张剪辑表",不碰渲染本身。渲染器拿到剪辑表后
走的还是原来那条路：fit mode、变速、转场、编码、拼接、字幕全部复用。

``combine_videos`` decides clip lengths itself: it slices sources into equal
chunks sized from the narration duration, loops when short and discards the
surplus. That is right for one-click rendering, but once a user has dragged an
in/out point the render must honour exactly that. This module turns a reviewed
scene list into an explicit edit list; the renderer keeps its own path.

Why image clips are special
---------------------------
文生图素材在**生成时**就被烘成了固定时长的 mp4(见
``material._render_openai_image_video``),所以它的源长度就是当初烘的那几秒。
要让一张图在成片里停更久,不能拉伸那段 mp4,必须拿原始 png 按新时长重渲。
原始 png 一直留在任务目录里,而 ``render_image_zoom_video`` 以
``(图片内容, 时长)`` 做内容寻址,所以重渲既可行也自动带缓存。

A generated image is baked into a fixed-length MP4 at generation time, so its
source is only as long as it was baked. Holding it longer means re-rendering
from the original PNG, which is still in the task directory, rather than
stretching the baked MP4.
"""

from __future__ import annotations

import bisect
from concurrent.futures import ThreadPoolExecutor
import hashlib
import os
from typing import Any, Iterable

from loguru import logger

from app.models.schema import ImageMotion
from app.services import scene_manifest
from app.utils import utils

# 低于这个长度的片段在成片里基本是一帧闪过，而且 30fps 下不足 6 帧，
# 转场也无从施加。拒绝比渲染出一段看不见的画面更有用。
MIN_CLIP_DURATION = 0.2

# 探测素材时长的结果按"路径 + 修改时间 + 大小"缓存。时间线每次打开都要
# 探测十几个素材，每次探测都要启动一次解码器；用户重生成某一段之后文件
# 变了，这三元组也会变，所以缓存不会把旧时长带到新素材上。
_duration_cache: dict[tuple[str, int, int], float] = {}

# 图片的内容寻址摘要同样按"路径 + 修改时间 + 大小"缓存。一次渲染要为十几
# 个场景各找一次原图，不缓存就是"场景数 × 图片数"次解码：26 张图、12 个
# 场景是 312 次,而其中 286 次算的是同一批摘要。
_image_digest_cache: dict[tuple[str, int, int], str] = {}


class TimelineError(scene_manifest.SceneError):
    """时间线层面的错误。继承 SceneError，沿用既有的 400 映射。"""


def _file_identity(path: str) -> tuple[str, int, int]:
    stat = os.stat(path)
    return (os.path.abspath(path), int(stat.st_mtime_ns), int(stat.st_size))


def probe_duration(path: str) -> float:
    """读取素材时长。

    这里不另起 ffprobe 子进程，而是复用 ``video`` 里那个已经处理过各种坏
    元数据的打开函数：同一个素材在探测和渲染两处必须得到同一个时长，否则
    用户拖到的出点会和渲染结果差一点。
    """
    if not path or not os.path.isfile(path):
        raise TimelineError(f"material is missing from disk: {path}")

    try:
        identity = _file_identity(path)
    except OSError as exc:
        raise TimelineError(f"cannot read material: {path} ({exc})") from exc

    cached = _duration_cache.get(identity)
    if cached is not None:
        return cached

    # 延迟导入：video 会拉起 moviepy 和 numpy，而 timeline 的纯计算函数
    # (normalise_timing 等) 被测试和接口层频繁导入，不该为此付这个代价。
    from app.services import video as video_service

    clip = None
    try:
        clip = video_service._open_video_clip_quietly(path)
        duration = float(clip.duration or 0.0)
    except Exception as exc:
        raise TimelineError(
            f"cannot read the duration of {os.path.basename(path)}: {exc}"
        ) from exc
    finally:
        if clip is not None:
            video_service.close_clip(clip)

    if duration <= 0:
        raise TimelineError(
            f"{os.path.basename(path)} reports a zero duration and cannot be trimmed"
        )

    _duration_cache[identity] = duration
    return duration


def baked_from_an_image(material: str) -> bool:
    """这段片子看起来是不是由一张图烘出来的——只看文件名，不碰磁盘。

    ``render_image_zoom_video`` 用 64 位十六进制摘要当文件名前缀，所以这个
    形状就是"图片烘出来的片段"的标记。``source_image_for`` 要把目录里每张
    png 都打开重算一遍摘要才能确认，那个代价不能放进列表接口；而界面只需要
    知道"这一段值不值得让用户往长里拖"，猜错的代价是服务端照旧夹回去并说
    一句 ``clamped``。
    """
    stem = os.path.basename(str(material or "")).split(".", 1)[0]
    return len(stem) == 64 and all(c in "0123456789abcdef" for c in stem.lower())


def source_image_for(task_id: str, material: str) -> str | None:
    """找回这段图片素材的原始 png，找不到返回 None。

    ``render_image_zoom_video`` 用 ``sha256(绝对路径 + 首帧形状 + 首帧字节)``
    当文件名前缀，所以反过来对任务目录里的每张 png 重算一次这个摘要就能配对。
    代价是打开若干张图片，因此只在用户真的要把某张图拉长时才调用，不在
    列表接口里顺手做。

    配不上就返回 None 而不是抛错：调用方据此把时长夹回源长度并说明原因，
    这比让整次渲染失败有用。
    """
    directory = os.path.dirname(os.path.abspath(material))
    stem = os.path.basename(material).split(".", 1)[0]
    if not stem or len(stem) != 64:
        # 不是内容寻址命名，说明这不是图片烘出来的片段。
        return None

    from app.services import video as video_service

    try:
        candidates = [
            os.path.join(directory, name)
            for name in sorted(os.listdir(directory))
            if os.path.splitext(name)[1].lower() in {".png", ".jpg", ".jpeg", ".webp"}
        ]
    except OSError:
        return None

    for candidate in candidates:
        try:
            identity = _file_identity(candidate)
        except OSError:
            continue
        cached = _image_digest_cache.get(identity)
        if cached is not None:
            if cached == stem:
                return candidate
            continue

        clip = None
        try:
            clip, resolved = video_service._open_image_clip_with_fallback(candidate)
            digest = hashlib.sha256(os.fsencode(os.path.abspath(resolved)))
            frame = clip.get_frame(0)
            digest.update(str(frame.shape).encode())
            digest.update(frame.tobytes())
            if clip.mask is not None:
                digest.update(clip.mask.get_frame(0).tobytes())
            hexdigest = digest.hexdigest()
            # 只有解析后的路径与候选路径一致时才缓存：回退打开可能换成另一个
            # 文件，那时这个摘要不属于这个缓存键。
            if os.path.abspath(resolved) == os.path.abspath(candidate):
                _image_digest_cache[identity] = hexdigest
            if hexdigest == stem:
                return resolved
        except Exception:
            continue
        finally:
            if clip is not None:
                video_service.close_clip(clip)
    return None


def _coerce_seconds(value: Any, *, field: str) -> float | None:
    if value is None or value == "":
        return None
    try:
        number = float(value)
    except (TypeError, ValueError) as exc:
        raise TimelineError(f"{field} must be a number, got {value!r}") from exc
    if number != number or number in (float("inf"), float("-inf")):
        raise TimelineError(f"{field} must be a finite number, got {value!r}")
    if number < 0:
        raise TimelineError(f"{field} cannot be negative, got {number}")
    return number


def normalise_timing(
    *,
    source_duration: float,
    trim_start: Any = None,
    duration: Any = None,
    clip_speed: float = 1.0,
    may_exceed_source: bool = False,
) -> dict:
    """把用户拖出来的入点和时长夹进这段素材真实存在的范围。

    ``duration`` 是**画面在成片里停留的时长**,而 ``trim_start``/``trim_end``
    是**源素材上的时间**。两者差一个变速倍率：0.5 倍速播 1 秒源画面会在成片
    里停 2 秒。把换算放在这里,界面和渲染器就不必各算一遍、也不会算歪。

    返回值带 ``clamped``,调用方可以据此告诉用户"你拖的比素材本身还长,已经
    按素材长度收住了",而不是悄悄改掉他的输入。
    """
    try:
        speed = float(clip_speed or 1.0)
    except (TypeError, ValueError):
        speed = 1.0
    if speed <= 0:
        speed = 1.0

    if source_duration <= 0:
        raise TimelineError("this material has no usable duration")

    start = _coerce_seconds(trim_start, field="trim_start") or 0.0
    clamped = False

    if start >= source_duration:
        # 入点拖到素材之外：收回到还能留下最短片段的位置。
        start = max(0.0, source_duration - MIN_CLIP_DURATION)
        clamped = True

    available_source = source_duration - start
    requested_screen = _coerce_seconds(duration, field="duration")
    if requested_screen is None:
        # 没指定就用剩下的全部，这与"未编辑的场景照旧"一致。
        source_span = available_source
    else:
        if requested_screen < MIN_CLIP_DURATION:
            raise TimelineError(
                f"duration must be at least {MIN_CLIP_DURATION} seconds, "
                f"got {requested_screen}"
            )
        source_span = requested_screen * speed
        if source_span > available_source + 1e-6 and not may_exceed_source:
            source_span = available_source
            clamped = True

    if source_span < MIN_CLIP_DURATION:
        raise TimelineError(
            f"only {available_source:.2f}s of this material is left after the "
            f"in-point; at least {MIN_CLIP_DURATION}s is needed"
        )

    # ``may_exceed_source`` 的那些就让出点越过素材长度：这一段会在出片时按
    # 这个长度重渲，到时候素材自然够长。夹在这里等于把用户刚拖出来的数字又
    # 改回去，而他并没有做错什么。
    end = start + source_span if may_exceed_source else min(
        source_duration, start + source_span
    )
    return {
        "trim_start": round(start, 3),
        "trim_end": round(end, 3),
        "duration": round((end - start) / speed, 3),
        "source_duration": round(source_duration, 3),
        "clamped": clamped,
    }


def motion_of(material: str) -> str:
    """这段烘出来的图片片段用的是哪种运镜，看不出来返回空串。

    ``render_image_zoom_video`` 的文件名是 ``<内容摘要>.<运镜>-<时长摘要>.mp4``，
    所以运镜就写在名字里。要这个函数是因为重渲时必须把它带上：按默认值重渲
    会把用户选的"静止"悄悄换成推近——在"把某一段拉长"那条路上，这件事以前
    就是这样发生的。
    """
    parts = os.path.basename(str(material or "")).split(".")
    if len(parts) < 3:
        return ""
    motion = parts[1].split("-", 1)[0]
    return motion if motion in {member.value for member in ImageMotion} else ""


def ensure_image_motion(task_id: str, material: str, motion: str) -> str:
    """按新的运镜重烘这一段图片素材，长度保持不变。

    运镜不是渲染期的效果：它在出图那一刻就被烘进 mp4 里了（见
    ``video.render_image_zoom_video``）。所以"这一段改成静止"只能从原图重渲
    一遍,而不是在渲染时加个参数。

    ``render_image_zoom_video`` 按"图片 + 时长 + 运镜"内容寻址，所以在
    zoom 和 static 之间来回切换时，第二次起直接命中磁盘上已有的文件，不会
    重新编码。

    找不到原图就抛错，而不是悄悄返回原片：用户在界面上挑了"静止"，拿回一段
    照旧在推近的画面，比一句"这一段改不了"更糟。
    """
    from app.services import video as video_service

    source_image = source_image_for(task_id, material)
    if not source_image:
        raise TimelineError(
            "this scene's picture cannot be re-rendered: its source image is "
            "no longer in the task folder (stock footage has none)"
        )
    # 长度照旧：改运镜不该顺手改这一段在成片里停多久。
    duration = round(max(MIN_CLIP_DURATION, probe_duration(material)), 2)
    rendered = video_service.render_image_zoom_video(
        source_image, duration, image_motion=motion
    )
    logger.info(
        f"re-rendered an image clip as {motion} for the timeline, "
        f"task_id: {task_id}, file: {os.path.basename(rendered)}"
    )
    return rendered


def ensure_image_length(task_id: str, material: str, needed_source: float) -> str:
    """要把一张图停得比烘出来的片段更久时，按新时长重渲一段。

    找不到原始图片就原样返回那段 mp4，由调用方把时长夹回去。这里不抛错：
    一个"只能停 5 秒"的限制不该让整次渲染失败。
    """
    source_image = source_image_for(task_id, material)
    if not source_image:
        # 网上下的视频走到这里是正常的：它本来就只有那么长。调用方会把出点
        # 夹回素材长度,所以这里说清楚"为什么停不了那么久",而不是报错。
        logger.info(
            f"cannot hold {os.path.basename(material)} for "
            f"{needed_source:.2f}s: no source image to re-render it from, "
            f"task_id: {task_id}"
        )
        return material

    from app.services import video as video_service

    # 取两位小数而不是取整：把 12 段画面铺满 64 秒旁白时每段是 5.33 秒，
    # 取整成 5 秒会凭空少掉 4 秒。两位小数同时也让内容寻址的缓存键稳定。
    target = round(max(MIN_CLIP_DURATION, needed_source), 2)
    # render_image_zoom_video 以 (图片, 时长, 运镜) 内容寻址，重复请求同一组
    # 参数直接命中已有文件，不会重复编码。
    #
    # 运镜要从现有片段的名字里读回来再带上：不带就是默认的 zoom，于是"把这
    # 一段停久一点"会顺手把一段静止画面换成推近的，而用户什么都没改。
    motion = motion_of(material) or "zoom"
    rendered = video_service.render_image_zoom_video(
        source_image, target, image_motion=motion
    )
    logger.info(
        f"re-rendered an image clip to {target:.2f}s for the timeline, "
        f"task_id: {task_id}, file: {os.path.basename(rendered)}"
    )
    return rendered


def _extend_images(task_id: str, wanted: list[tuple[str, float]]) -> dict:
    """把要停更久的那些图片片段按新时长重渲，几段同时渲。

    返回 ``{(素材, 要的长度): 渲好的片段}``。每一段的结果和一段一段渲出来的
    完全一样（同一个函数、同样的参数、内容寻址的同一个文件名），只是不排队。
    同一组参数只渲一次。
    """
    unique = list(dict.fromkeys(wanted))
    if not unique:
        return {}
    from app.services import video as video_service
    from app.utils import logging_utils

    def extend(pair):
        material, needed = pair
        return ensure_image_length(task_id, material, needed)

    workers = min(video_service._get_clip_processing_concurrency(), len(unique))
    if workers <= 1:
        return {pair: extend(pair) for pair in unique}
    with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="image-length") as pool:
        # 日志要归到发起出片的那个任务上（见 bind_log_scope）。
        rendered = list(pool.map(logging_utils.bind_log_scope(extend), unique))
    return dict(zip(unique, rendered))


#: Where the held copies of clips are kept, inside the video's own folder. A
#: folder of its own so that the list of a video's earlier media, which reads
#: only the files beside the manifest, never offers one as a clip to pick.
HELD_DIR = "held"


def held_seconds(source_duration: float, trim_start: Any, needed_source: Any) -> float:
    """How long a scene outlasts the footage it shows, in source seconds."""
    try:
        over = float(needed_source) - (float(source_duration) - float(trim_start or 0.0))
    except (TypeError, ValueError):
        return 0.0
    return round(over, 3) if over > 1e-6 else 0.0


def ensure_video_length(task_id: str, material: str, needed_source: float) -> str:
    """A copy of this clip that holds its last frame until it is long enough.

    A scene may be set longer than the clip it shows. A picture is drawn again
    at the new length (``ensure_image_length``); footage has no more frames to
    give, so its last one stays on screen for the rest — what a video editor
    does when a clip is dragged past its end.

    ``needed_source`` is measured from the start of the file, like the length
    ``ensure_image_length`` takes. The copy is named after the file it was made
    from and the length, so asking again for the same one costs nothing.
    Returns the material untouched when it is already long enough, and when
    ffmpeg fails: the caller then cuts the scene at the clip's end, as before,
    rather than losing the whole render to one scene.
    """
    import subprocess

    source_duration = probe_duration(material)
    if float(needed_source) <= source_duration + 1e-6:
        return material
    # A few frames over what is asked. A file is a whole number of frames
    # long, and one that came out a frame short would cut the scene short by
    # that much; what is over is simply not shown.
    target = round(max(MIN_CLIP_DURATION, float(needed_source)) + 0.1, 2)

    try:
        path, modified, size = _file_identity(material)
    except OSError:
        return material
    digest = hashlib.sha256(f"{path}|{modified}|{size}|{target:.2f}".encode()).hexdigest()
    folder = os.path.join(os.path.dirname(path), HELD_DIR)
    held = os.path.join(folder, f"held-{digest[:24]}.mp4")
    if os.path.isfile(held) and os.path.getsize(held) > 0:
        return held

    os.makedirs(folder, exist_ok=True)
    part = held + ".part.mp4"
    extra = target - source_duration
    done = subprocess.run(
        [utils.get_ffmpeg_binary(), "-v", "error", "-y", "-i", material,
         # A little more than is asked for, then cut to the length exactly:
         # the filter rounds to whole frames and a frame short would show.
         "-vf", f"tpad=stop_mode=clone:stop_duration={extra + 0.5:.3f}",
         "-t", f"{target:.3f}",
         # The finished video never carries a clip's own sound.
         "-an", "-c:v", "libx264", "-preset", "medium", "-crf", "16",
         "-pix_fmt", "yuv420p", part],
        stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    if done.returncode != 0 or not os.path.isfile(part):
        try:
            os.remove(part)
        except OSError:
            pass
        logger.warning(
            f"could not hold the last frame of {os.path.basename(material)} to "
            f"{target:.2f}s; the scene ends where the clip does, task_id: {task_id}: "
            f"{done.stderr.decode('utf-8', 'replace')[-200:]}"
        )
        return material
    os.replace(part, held)
    logger.info(
        f"held the last frame of {os.path.basename(material)} for {extra:.2f}s "
        f"to cover a {target:.2f}s scene, task_id: {task_id}"
    )
    return held


def _hold_videos(task_id: str, wanted: list[tuple[str, float]]) -> dict:
    """Hold the last frame of each of these clips, several at a time.

    Returns ``{(material, length): the clip to use}``, like ``_extend_images``.
    """
    unique = list(dict.fromkeys(wanted))
    if not unique:
        return {}
    from app.services import video as video_service
    from app.utils import logging_utils

    def hold(pair):
        material, needed = pair
        return ensure_video_length(task_id, material, needed)

    workers = min(video_service._get_clip_processing_concurrency(), len(unique))
    if workers <= 1:
        return {pair: hold(pair) for pair in unique}
    with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="video-hold") as pool:
        made = list(pool.map(logging_utils.bind_log_scope(hold), unique))
    return dict(zip(unique, made))


def build_edit_list(
    task_id: str,
    scenes: Iterable[dict],
    *,
    clip_speed: float = 1.0,
) -> list[dict]:
    """按场景顺序算出渲染器要的剪辑表。

    每一项只有 ``path``/``start``/``end``——这正是 ``process_one_clip`` 已经
    会处理的三个字段,所以渲染器那边不需要新的片段语义,只需要"别再自己切了"。

    没编辑过时长的场景同样会进剪辑表(用素材全长),这样"用户只拖了第 3 段"
    也不会让其余片段回到自动切片逻辑、长度全变。
    """
    # 先把每一段看一遍：素材是哪个、多长、要不要按新时长重渲。重渲放到下面
    # 一起做，几段同时渲——一段一段排着队来的时候，一条 140 段的片子光这一步
    # 就是十几分钟，而机器的大半核心都闲着。
    prepared: list[dict] = []
    for scene in scenes:
        material = scene_manifest.resolve_material(task_id, scene.get("material"))
        source_duration = probe_duration(material)

        requested = scene.get("duration")
        trim_start = scene.get("trim_start") or 0.0
        needed_source = None
        if requested is not None:
            try:
                needed_source = float(requested) * max(float(clip_speed or 1.0), 1e-6)
            except (TypeError, ValueError):
                needed_source = None

        # 图片片段要停更久时先重渲，再按新的源长度算入出点。
        #
        # 判断"能不能拉长"不能只看扩展名：图片素材在生成时就烘成了固定长度
        # 的 mp4(见 material._render_openai_image_video),扩展名一律是
        # .mp4。只按扩展名筛会把每一段图片都当成"拉不长的视频",于是 12 段
        # 5 秒画面永远铺不满 64 秒旁白——用户看到的就是"成片比列表多一段、
        # 第一张图出现两次"。
        #
        # 所以条件是"不是视频文件,或者能找回它的原图"。``source_image_for``
        # 认的是内容寻址的文件名,网上下的视频对不上,会立刻返回 None,那一段
        # 仍然按素材长度夹回去。
        #
        # Whether a clip can be held longer is not an extension question:
        # generated images are baked to a fixed-length MP4, so they all end in
        # .mp4. Sniffing the extension alone treats every picture as an
        # unstretchable video, and twelve five-second clips can then never
        # cover a 64s narration. The test is therefore "not a video file, or
        # its source image is still on disk" — a downloaded video matches
        # neither: it has no more frames to give, so its last one is held for
        # the rest of the scene (``ensure_video_length``). The scene is as long
        # as the user made it either way.
        extend_to = hold_to = None
        if needed_source is not None and (
            needed_source > source_duration - float(trim_start) + 1e-6
        ):
            if (
                scene_manifest.material_kind(material) != "video"
                or source_image_for(task_id, material) is not None
            ):
                extend_to = float(trim_start) + needed_source
            else:
                hold_to = float(trim_start) + needed_source
        prepared.append({
            "scene": scene, "material": material, "source_duration": source_duration,
            "requested": requested, "trim_start": trim_start, "extend_to": extend_to,
            "hold_to": hold_to,
        })

    extended_clips = _extend_images(
        task_id,
        [(item["material"], item["extend_to"]) for item in prepared
         if item["extend_to"] is not None],
    )
    held_clips = _hold_videos(
        task_id,
        [(item["material"], item["hold_to"]) for item in prepared
         if item["hold_to"] is not None],
    )

    edit_list: list[dict] = []
    for position, item in enumerate(prepared):
        scene = item["scene"]
        material = item["material"]
        source_duration = item["source_duration"]
        requested = item["requested"]
        trim_start = item["trim_start"]
        if item["extend_to"] is not None:
            extended = extended_clips[(material, item["extend_to"])]
            if extended != material:
                material = extended
                source_duration = probe_duration(material)
        elif item["hold_to"] is not None:
            held = held_clips[(material, item["hold_to"])]
            if held != material:
                material = held
                source_duration = probe_duration(material)

        timing = normalise_timing(
            source_duration=source_duration,
            trim_start=trim_start,
            duration=requested,
            clip_speed=clip_speed,
        )
        if timing["clamped"]:
            logger.warning(
                f"scene {position} timing was clamped to the material length, "
                f"task_id: {task_id}, material: {os.path.basename(material)}"
            )
        # A picture with a camera move must not also drift on its own. The
        # editor bakes it as a still when the move is put on, but a picture
        # drawn afterwards (or one whose move came from the scene plan) is
        # baked with the video's own motion again: make it still here.
        if (isinstance(scene.get("camera"), dict) and scene["camera"].get("move")
                and motion_of(material) not in ("", "static")):
            try:
                material = ensure_image_motion(task_id, material, "static")
            except Exception as exc:  # it then moves twice, which is better than not rendering
                logger.info(
                    f"scene {position} keeps its own motion under its camera move: {exc}")
        entry = {
            "path": material,
            "start": timing["trim_start"],
            "end": timing["trim_end"],
        }
        # 这一段自己挑的转场。没挑过就不写这个键，渲染器照旧用整条片子的
        # 那一个设置。
        transition = str(scene.get("transition") or "").strip()
        if transition:
            entry["transition"] = transition
        cut_sound = str(scene.get("cut_sound") or "").strip()
        if cut_sound:
            entry["cut_sound"] = cut_sound
        camera = scene.get("camera")
        if isinstance(camera, dict) and camera.get("move"):
            # "baked" is the editor's own note, not part of the move.
            entry["camera"] = {key: value for key, value in camera.items() if key != "baked"}
        edit_list.append(entry)

    if not edit_list:
        raise TimelineError("the timeline has no scenes to render")
    return edit_list


def timeline_total(edit_list: Iterable[dict], *, clip_speed: float = 1.0) -> float:
    """剪辑表在成片里的总时长（已折算变速）。"""
    try:
        speed = max(float(clip_speed or 1.0), 1e-6)
    except (TypeError, ValueError):
        speed = 1.0
    return sum(
        max(0.0, float(item.get("end", 0)) - float(item.get("start", 0))) / speed
        for item in edit_list
    )


def _natural_length(
    task_id: str,
    scene: dict,
    *,
    clip_speed: float,
    clip_duration: float | None,
    probe: bool = True,
) -> float:
    """一个场景在"没人拖过时间线"时的自然长度。

    这是渲染器自动切片会给它的长度：素材本身的长度（扣掉入点、折算变速），
    再被 ``max_clip_duration`` 截一刀。读不出素材时退回请求的单段时长，而
    不是抛错——时间线上少一段画面比显示一个近似时长更糟。

    ``probe`` 关掉时一律按请求的单段时长估算，不启动解码器。这只在"某段素材
    本身短于 max_clip_duration"时与真实值不同：图片素材是按这个时长烘出来
    的，网上下的视频通常更长，所以估算值在绝大多数任务里就是真实值。审片
    列表走这条路（它每次页面重跑都要算一遍），时间线编辑器则真探测。
    """
    timing = scene_manifest.scene_timing(scene)
    if timing["duration"] is not None:
        return max(MIN_CLIP_DURATION, float(timing["duration"]))

    if not probe:
        return max(MIN_CLIP_DURATION, float(clip_duration or MIN_CLIP_DURATION))

    try:
        material = scene_manifest.resolve_material(task_id, scene.get("material"))
        source_duration = probe_duration(material)
    except scene_manifest.SceneError as exc:
        logger.warning(
            f"cannot measure scene {scene.get('index')} of {task_id}: {exc}; "
            "assuming the requested clip length"
        )
        return max(MIN_CLIP_DURATION, float(clip_duration or MIN_CLIP_DURATION))

    held = (source_duration - timing["trim_start"]) / clip_speed
    if clip_duration:
        held = min(held, float(clip_duration))
    return max(MIN_CLIP_DURATION, held)


def cycle_windows(windows: list[dict], target: Any = 0.0) -> list[dict]:
    """把一组时间段按顺序重播到铺满旁白，每一项带上它属于哪个场景。

    画面在"一张图最多停多久"的上限之内铺不满旁白时会整组轮播，于是第 i
    段画面在成片里出现不止一次。旁白分配必须按这条真实时间线来做：只看
    第一轮的话，第一轮之后的每一句都没有任何时间段与之重叠，会全部堆到
    最后一个场景上——用户看到的就是最后一段画面挂着半篇旁白。

    When the pictures cycle, scene *i* appears more than once, and narration
    has to be split over that real timeline. Looking only at the first pass
    leaves every later line with no overlapping window, so they all pile onto
    the last scene.
    """
    windows = list(windows or [])
    if not windows:
        return []
    try:
        limit = max(0.0, float(target or 0.0))
    except (TypeError, ValueError):
        limit = 0.0

    cycled: list[dict] = []
    elapsed = float(windows[0]["start"])
    position = 0
    # 每段至少 MIN_CLIP_DURATION，所以轮数有限；这里再加一道硬上限，
    # 防止某段算出 0 长度时转不出去。
    guard = max(len(windows) * 100, len(windows))
    while position < guard:
        source = windows[position % len(windows)]
        length = max(0.0, float(source["end"]) - float(source["start"]))
        cycled.append(
            {
                "start": round(elapsed, 3),
                "end": round(elapsed + length, 3),
                "scene": position % len(windows),
            }
        )
        elapsed += length
        position += 1
        covered = not limit or elapsed >= limit - MIN_CLIP_DURATION
        if position >= len(windows) and covered:
            break
        if length <= 0 and position >= len(windows):
            break
    return cycled


def _windows_from_cues(cues: list[dict], target: float) -> list[dict]:
    """一段画面一句旁白时，画面的时间段就是那句话的时间段。

    为什么不按比例平分：平分出来的每段一样长，可旁白不是。29 句里
    "in Texas" 只念了 0.7 秒，后面那句念了 5 秒，平分成每段 3.3 秒之后
    第一张之后就开始错位，而且越往后偏得越多——用户看到的就是"图和声音
    不同步"。每句话念了多久，字幕里现成就有，用它对出来的是精确同步。

    边界放在"下一句开始"而不是"这一句结束"：两句之间的停顿要归给前一张
    图，否则每个停顿都会在轨道上留一条缝，成片里就是一帧黑。第一张从 0
    开始、最后一张延到音频结尾，同样是为了不留缝。

    One window per spoken line, taken from the subtitle cues rather than
    spread evenly: lines are not equally long, so an even spread drifts
    further with every line. Boundaries sit at the *next* line's start so
    the pause between two lines belongs to the picture already on screen,
    leaving no gap to render as a black frame.
    """
    windows: list[dict] = []
    for index, cue in enumerate(cues):
        try:
            start = 0.0 if index == 0 else float(cues[index]["start"])
            end = (
                float(cues[index + 1]["start"])
                if index + 1 < len(cues)
                else max(float(cue["end"]), target)
            )
        except (TypeError, ValueError, KeyError):
            return []
        if end <= start:
            # 字幕时间不单调（损坏或重叠）时放弃整条，交回按比例铺。
            # 一段零长或负长的画面会让渲染器直接崩，比对不齐糟得多。
            return []
        windows.append({"start": round(start, 3), "end": round(end, 3)})
    return windows


def picture_ceiling(task_id: str) -> float:
    """一张图最多该停多久，按这条任务当时的设置读。

    读任务自己的 params，而不是现在的配置：老任务是按当时的设置出的图，用
    今天的默认值去评判它只会给出一堆没法处理的告警。任务里没有这个字段时才
    退回配置，再退回 0（不限）。
    """
    try:
        params = scene_manifest.load_raw(task_id).get("params") or {}
    except Exception:  # pragma: no cover - 读不到清单不该让时间线打不开
        params = {}
    value = params.get("max_image_scene_duration")
    if value is None:
        try:
            from app.config import config

            value = config.app.get("max_image_scene_duration", 0.0)
        except Exception:  # pragma: no cover
            value = 0.0
    try:
        return max(0.0, float(value or 0.0))
    except (TypeError, ValueError):
        return 0.0


def _report_long_holds(task_id: str, windows: list[dict]) -> None:
    """哪几张图停得比上限还久，明说出来。

    为什么只是说，而不是切开
    ------------------------
    这里不能靠切窗口来强制上限。推拉镜头是**烘进素材**的（``.zoom-*.mp4``,
    见 ``material._render_openai_image_video``），所以把一段窗口切成相邻的几
    片，放出来和原来一模一样——观众看到的还是那一个连续的长镜头，只是剪辑表
    长了几项。让每一片都从头开始放倒是能看出变化，可那是同一个推拉镜头重放
    两三遍，像卡带，比一个慢镜头更难看。

    真正能把上限落实的地方是出图之前：``max_image_scene_duration`` 会把念得
    太长的句子拆回分句，于是那段时间由**几张不同的图**来填。到了这一步图已
    经画完了，数量是定的——这时候要么让图停满那句话（同步，但停得久），要么
    让它早走（画面和声音开始错开）。同步更重要，所以保持停满，并且如实说出
    来：知道是哪几句，用户才能回去把它们拆开重画。

    The cap cannot be enforced here. The zoom is baked into the material, so
    slicing a window into adjacent pieces renders identically, and restarting
    each piece replays the same zoom like a stuck tape. The cap belongs before
    the pictures are drawn, where a long line is split into clauses and gets
    several different pictures. By this point the count is fixed: holding is
    the only option that stays in sync, so it holds and says which lines did
    it.
    """
    ceiling = picture_ceiling(task_id)
    if not ceiling:
        return
    over = [
        (position, window["end"] - window["start"])
        for position, window in enumerate(windows)
        if window["end"] - window["start"] > ceiling + 0.05
    ]
    if not over:
        return
    longest = max(length for _, length in over)
    listed = ", ".join(f"{position} ({length:.1f}s)" for position, length in over[:8])
    if len(over) > 8:
        listed += f", +{len(over) - 8} more"
    logger.warning(
        f"{len(over)} of {len(windows)} pictures are held longer than the "
        f"{ceiling:.1f}s limit, up to {longest:.1f}s, because that is how long "
        f"their narration line runs: scenes {listed}. They stay in sync this "
        f"way; to shorten them, split those lines so each part gets its own "
        f"picture."
    )


def _counts_from_scene_narration(scenes: list[dict]) -> list[int]:
    """每段画面占几条字幕，照它自己存着的那句旁白数。

    为什么优先用它
    --------------
    这是当时真正用的分组，不是事后重算的一套。只要出图的分组规则带上参数
    （比如"一张图最多停 8 秒"会把长句拆开），从脚本重算就对不上，而对不上
    的后果是整条退回平均铺——同步白做，而且不会报错，很难查。

    The scene already records the line it illustrates, which is the grouping
    that was actually used. Re-deriving it from the script disagrees as soon
    as the grouping takes a parameter, and a disagreement silently falls back
    to an even spread rather than failing loudly.
    """
    counts: list[int] = []
    for scene in scenes or []:
        text = str(scene.get("narration") or "").strip()
        if not text:
            return []
        count = len(utils.split_string_by_punctuations(text))
        if count < 1:
            return []
        counts.append(count)
    return counts


def match_scenes_to_cues(
    cues: list[dict], narrations: list[str]
) -> tuple[list[float], int]:
    """每一段从第几秒开始念，照它自己的台词在字幕里找。

    返回 ``(每段的开始时间, 第一个找不到的段的位置)``；全找到时位置是 ``-1``。

    为什么按文字找，而不是数条数
    ----------------------------
    数条数的前提是"一段占整数条字幕"。一句话配两张图时不成立：
    "and it took nearly four decades for them / to learn what had become of
    her." 是**一条**字幕、两段画面，第二段从这条字幕的中间开始。把它拆成两
    条字幕来凑整数，就是把一句话录成了两句——那正是不能做的事。

    所以把字幕连成一串字母，每一段顺着往下认领自己那几个字。落在一条字幕中
    间的那个点，按字数在这条字幕的时间里折算：一条字幕就三四秒，按字数折
    算差不出十分之几秒。

    一段没接在上一段后面（中间有一段被删了）时，从后面的字幕开头里找它——
    被删的那几句归前一张图，念着的时候它接着停。

    Counting subtitle lines assumes a scene covers whole lines. A sentence
    shown over two pictures breaks that: it is one line and two scenes, the
    second starting inside the line. So the lines are joined into one run of
    letters and each scene claims its own; a point inside a line is placed
    by its share of the line's letters. A scene that does not follow the one
    before it (a scene was deleted) is looked for at the start of a later
    line.
    """
    keys = [utils.spoken_key(cue.get("text")) for cue in cues]
    offsets: list[int] = []
    total = 0
    for key in keys:
        offsets.append(total)
        total += len(key)
    spoken = "".join(keys)

    def seconds_at(position: int) -> float:
        # 同一个位置上可能排着几条空字幕（只有标点的）；最后那条才是有字的。
        index = bisect.bisect_right(offsets, position) - 1
        start = float(cues[index]["start"])
        inside = position - offsets[index]
        if not inside or not keys[index]:
            return start
        return start + (float(cues[index]["end"]) - start) * inside / len(keys[index])

    starts: list[float] = []
    at = 0
    for position, narration in enumerate(narrations):
        wanted = utils.spoken_key(narration)
        if not wanted:
            return starts, position
        found = at if spoken.startswith(wanted, at) else next(
            (offset for offset, key in zip(offsets, keys)
             if key and offset > at and spoken.startswith(wanted, offset)),
            -1,
        )
        if found < 0 or found >= total:
            return starts, position
        try:
            starts.append(seconds_at(found))
        except (TypeError, ValueError, KeyError):
            return starts, position
        at = found + len(wanted)
    return starts, -1


def _windows_from_spoken_text(
    cues: list[dict], scenes: list[dict], target: float
) -> list[dict]:
    """每一段画面的窗口，照它的台词在字幕里的位置（:func:`match_scenes_to_cues`）。

    有一段认不出来就返回空，交回上面：宁可对得不够准，也不把一句的时间安到
    另一句的画面上。
    """
    if not cues or not scenes:
        return []
    narrations = [str(scene.get("narration") or "") for scene in scenes]
    # 只有场景存着的台词合起来正好是整条旁白时才认。旧任务里存的是按下标配
    # 的那一份（两张图存着前两句，后面还有两句没人管）：照它排，等于把缓存
    # 当成了事实。
    if "".join(utils.spoken_key(text) for text in narrations) != "".join(
            utils.spoken_key(cue.get("text")) for cue in cues):
        return []
    starts, missing = match_scenes_to_cues(cues, narrations)
    if missing >= 0:
        return []
    try:
        end = max(float(cues[-1]["end"]), target)
    except (TypeError, ValueError, KeyError):
        return []
    # 和 ``_windows_from_cues`` 一样：第一段从 0 开始，每段到下一段开始为止。
    edges = [0.0] + starts[1:] + [end]
    windows: list[dict] = []
    for start, stop in zip(edges, edges[1:]):
        if stop <= start:
            return []
        windows.append({"start": round(start, 3), "end": round(stop, 3)})
    return windows


def spoken_windows(
    task_id: str, cues: list[dict], scenes: list[dict], target: float
) -> list[dict]:
    """没人拖过的片子，每一段画面照它那句旁白该占的时间段；排不出来是空。

    渲染器和时间线界面都从这里拿，账只有一本。

    条数相等不等于一对一：一段占两条字幕、另一句话配了两张图，条数也正好
    相等。所以场景存着台词时先看它们数出来的条数对不对得上。
    """
    if not cues or not scenes:
        return []
    counts = _counts_from_scene_narration(scenes)
    one_each = len(cues) == len(scenes)
    if one_each and (not counts or sum(counts) == len(cues)):
        return _windows_from_cues(cues, target)
    windows = _windows_from_grouped_cues(task_id, cues, scenes, target)
    if not windows and one_each:
        return _windows_from_cues(cues, target)
    return windows


def _windows_from_grouped_cues(
    task_id: str, cues: list[dict], scenes: list[dict], target: float
) -> list[dict]:
    """一张图配一整句话时，这一句占的那几条字幕合成一段窗口。

    配音和字幕是按逗号断的，画面是按句子来的，两边条数本来就不等。要把画面
    对到声音上，就得知道这一句占了哪几条字幕——条数由同一段脚本、同一个
    ``split_narration_into_sentences`` 算出来，两边不会各算一套。

    对不上就返回空，交回上面按比例铺：宁可对得不够准，也不能把某一句的时间
    安到另一句的画面上——那看起来像是图配错了，比平均铺更难查。

    The voice and subtitles are split on commas while the pictures follow
    sentences, so the counts differ by design. Both sides derive the mapping
    from the same script with the same function; a mismatch returns nothing
    and falls back rather than pinning one line's time to another's picture.
    """
    # 先照每段画面自己存着的那句旁白去数。
    #
    # 从脚本重新断一遍句，等于让时间线自己再算一套分组。只要分组规则带上了
    # 参数——"一张图最多停 8 秒"就会把长句拆开——两边算出来的就不是一套东西，
    # 而不一致的后果不是报错，是整条退回平均铺，同步白做。场景里存的
    # narration 就是当时真正用的分组，照它数不会错。
    counts = _counts_from_scene_narration(scenes)

    if counts and sum(counts) != len(cues):
        # 每段都存着台词，条数却对不上：有一句话配了几张图，那几段合起来才
        # 是一条字幕。照文字去认每一段从哪儿开始。
        matched = _windows_from_spoken_text(cues, scenes, target)
        if matched:
            return matched

    if not counts or sum(counts) != len(cues):
        # 旧任务可能没存 narration，或者脚本后来被改过。退回从脚本重算，
        # 并且带上这条任务当时用的上限,而不是用现在的默认值。
        try:
            raw = scene_manifest.load_raw(task_id)
        except Exception:  # pragma: no cover - 读不到脚本不该让时间线打不开
            return []
        script = str(raw.get("script") or "")
        if not script.strip():
            return []
        cap = 0.0
        try:
            cap = float((raw.get("params") or {}).get("max_image_scene_duration") or 0.0)
        except (TypeError, ValueError):
            cap = 0.0
        counts = [
            count
            for _, count in utils.split_narration_into_sentences(
                utils.remove_pause_tags(script), max_seconds=cap
            )
        ]

    if len(counts) != len(scenes) or sum(counts) != len(cues):
        return []

    merged: list[dict] = []
    at = 0
    for count in counts:
        if count < 1:
            return []
        merged.append({"start": cues[at]["start"], "end": cues[at + count - 1]["end"]})
        at += count
    return _windows_from_cues(merged, target)


def plan_windows(
    task_id: str,
    scenes: Iterable[dict],
    *,
    audio_duration: Any = 0.0,
    clip_speed: Any = 1.0,
    clip_duration: Any = None,
    probe: bool = True,
) -> list[dict]:
    """每个场景在成片里实际占据的时间段。

    Why this exists
    ---------------
    场景列表原来按下标把第 i 段画面配第 i 句旁白。关键词个数和旁白句数一旦
    不同——12 个关键词配 28 句旁白是常态——这个配对就是错的：第 7 段画面
    在成片里播在 30 秒处，那里念的是第 16 句，界面却写着第 7 句。用户看到
    的"场景"和他听到的声音对不上，于是以为渲染器换掉了图片。

    The scene list used to pair picture *i* with narration line *i*. The term
    count and the line count are rarely equal — 12 keywords against 28 lines
    is typical — and then the pairing is simply wrong: picture 7 plays at
    0:30, where line 16 is spoken, while the list claims line 7. Nothing is
    out of order in the render; the list is lying about it.

    没人拖过时间线时这里按比例铺满旁白，与 ``auto_fit_edit_list`` 用的是同
    一套数字，所以界面上写的时间段就是渲染器真正会用的时间段。拖过之后按
    拖出来的长度算，不再缩放——那才是用户要的结果。
    """
    scenes = list(scenes or [])
    if not scenes:
        return []

    try:
        speed = max(float(clip_speed or 1.0), 1e-6)
    except (TypeError, ValueError):
        speed = 1.0
    try:
        target = max(0.0, float(audio_duration or 0.0))
    except (TypeError, ValueError):
        target = 0.0
    try:
        cap = float(clip_duration) if clip_duration else None
    except (TypeError, ValueError):
        cap = None

    # 一段画面配一句旁白时，先按那句话真正念了多久来铺。这是精确同步，
    # 下面按比例平分只是没有逐句时间时的近似。条数不等就不能这么认——
    # 那说明画面和句子本来就不是一对一的，按位置对齐只会对错。
    #
    # 用户拖过时间线之后一律按他拖出来的长度算：他看着波形对齐的结果，
    # 不该被我们再按字幕重算一遍。
    if not scene_manifest.has_timing_edits(scenes):
        cues = scene_manifest.narration_segments(task_id)
        # 一段画面一条字幕时直接用；一张图配一整句话时先把那几条合起来；
        # 一句话配几张图时照文字把这条字幕分给它们。
        spoken = spoken_windows(task_id, cues, scenes, target)
        if spoken:
            _report_long_holds(task_id, spoken)
            return spoken

    lengths = [
        _natural_length(
            task_id, scene, clip_speed=speed, clip_duration=cap, probe=probe
        )
        for scene in scenes
    ]

    # 拖过时间线的任务按它拖出来的长度渲染，不缩放；没拖过的按比例铺满旁白。
    #
    # 放大时绝不越过 ``max_clip_duration``。那是用户填的"一张图最多停多久"
    # 的上限,不是起点：12 张图配 72 秒旁白时按比例要停 6 秒,而用户明明填的
    # 是 3 秒。铺不满就让它铺不满——缺口由 ``auto_fit_edit_list`` 轮播补齐,
    # 界面也会如实说"每张图播了两遍",这比悄悄把 3 秒变成 6 秒诚实。
    # 缩小不受此限：28 张图配 72 秒旁白时每张 2.57 秒,本来就在上限以内。
    #
    # Scaling up never crosses max_clip_duration. It is the ceiling the user
    # typed for how long one picture may hold, not a starting point: twelve
    # pictures across a 72s narration want six seconds each when the user
    # asked for three. Falling short is the honest outcome — the gap is
    # covered by cycling in ``auto_fit_edit_list`` and stated in the UI.
    # Scaling down is unaffected; it stays under the ceiling by definition.
    total = sum(lengths)
    if not scene_manifest.has_timing_edits(scenes) and target > 0 and total > 0:
        factor = target / total
        lengths = [
            min(length * factor, cap) if cap and factor > 1 else length * factor
            for length in lengths
        ]

    windows: list[dict] = []
    elapsed = 0.0
    for length in lengths:
        windows.append({"start": round(elapsed, 3), "end": round(elapsed + length, 3)})
        elapsed += length
    return windows


def _cycle_to_cover(
    edit_list: list[dict], target: float, speed: float
) -> list[dict]:
    """按顺序重播这组片段，直到铺满旁白；最后一段裁到正好收尾。

    返回的仍然是一张"所见即所得"的剪辑表：界面上有几张图,成片里就是这几
    张图按顺序轮播,而不是渲染器自己随机挑几段补。
    """
    covered = timeline_total(edit_list, clip_speed=speed)
    if covered <= 0:
        return edit_list

    filled = list(edit_list)
    position = 0
    while target - covered > MIN_CLIP_DURATION:
        item = dict(edit_list[position % len(edit_list)])
        length = (float(item["end"]) - float(item["start"])) / speed
        remaining = target - covered
        if length > remaining:
            item["end"] = round(float(item["start"]) + remaining * speed, 3)
            length = remaining
        filled.append(item)
        covered += length
        position += 1

    logger.info(
        f"{len(edit_list)} scenes cover {timeline_total(edit_list, clip_speed=speed):.2f}s "
        f"of a {target:.2f}s narration at the configured clip length; "
        f"cycling them to {len(filled)} clips rather than holding each longer"
    )
    return filled


def auto_fit_edit_list(
    task_id: str,
    scenes: Iterable[dict],
    *,
    audio_duration: Any = 0.0,
    clip_speed: Any = 1.0,
    clip_duration: Any = None,
) -> list[dict]:
    """把场景按 ``plan_windows`` 的时间段铺满旁白，返回剪辑表。

    没有这一步时，渲染器会把 12 段 5 秒画面拼成 60 秒，然后把第 1 段再接到
    64 秒旁白的尾巴上。用户在列表里看到 12 段，成片里却看到 13 段、而且第一
    张图出现两次。按时间段渲染之后，列表有几段成片就有几段。

    Without this the renderer lays 12 five-second clips end to end for 60s and
    then loops clip 1 to cover a 64s narration: the list shows 12 pictures and
    the video shows 13, with the first one twice. Rendering the planned
    windows means the list and the video hold the same scenes.
    """
    scenes = list(scenes or [])
    windows = plan_windows(
        task_id,
        scenes,
        audio_duration=audio_duration,
        clip_speed=clip_speed,
        clip_duration=clip_duration,
    )
    planned = []
    for scene, window in zip(scenes, windows):
        held = round(window["end"] - window["start"], 3)
        planned.append({**scene, "duration": held})

    try:
        speed = max(float(clip_speed or 1.0), 1e-6)
    except (TypeError, ValueError):
        speed = 1.0
    try:
        target = max(0.0, float(audio_duration or 0.0))
    except (TypeError, ValueError):
        target = 0.0
    try:
        cap = float(clip_duration) if clip_duration else None
    except (TypeError, ValueError):
        cap = None

    edit_list = build_edit_list(task_id, planned, clip_speed=speed)
    if not target or not planned:
        return edit_list

    # 上限之内铺不满旁白时轮播，而不是把每张图停得更久。
    #
    # 用户把"一张图最多停多久"填成 3 秒,12 张图就只有 36 秒,旁白却有 72
    # 秒。把每张拉到 6 秒等于无视他填的数字；轮播则是旧渲染器一直以来的做
    # 法,区别只在于现在这件事会被明说出来,而不是悄悄多出一段。
    #
    # When the pictures cannot cover the narration within the ceiling, cycle
    # them rather than holding each one longer. Three seconds times twelve is
    # thirty-six against a seventy-two second narration; stretching to six
    # would ignore the number the user typed.
    if sum(float(item.get("duration") or 0.0) for item in planned) + MIN_CLIP_DURATION < target:
        return _cycle_to_cover(edit_list, target, speed)

    # 把差额补在最后一段上。
    #
    # 重渲一张图得到的时长会被帧率量化：要 5.33 秒，30fps 下拿到的是 5.30
    # 秒。12 段各差 0.03 秒,加起来就是 0.4 秒——旁白最后那半句会被切掉。
    # 这里把累计误差一次性加到最后一段,而不是让它分散在每段上。
    #
    # Re-rendering an image quantises to whole frames, so twelve clips each a
    # frame short add up to a cut-off final line. The accumulated error goes
    # onto the last clip in one go.
    for _ in range(3):
        gap = target - timeline_total(edit_list, clip_speed=speed)
        if abs(gap) <= 0.05:
            break
        held = float(planned[-1].get("duration") or 0.0)
        adjusted = round(max(MIN_CLIP_DURATION, held + gap), 3)
        if cap and adjusted > cap:
            # 补误差也不能越过用户填的上限。
            adjusted = round(float(cap), 3)
        if abs(adjusted - held) < 1e-3:
            break
        planned[-1] = {**planned[-1], "duration": adjusted}
        # 只重算最后一段：重算整张剪辑表会把前面十几段都再探测、再找一次
        # 原图,而它们的时长根本没变。
        retried = edit_list[:-1] + build_edit_list(
            task_id, [planned[-1]], clip_speed=speed
        )
        if abs(target - timeline_total(retried, clip_speed=speed)) >= abs(gap):
            # 没变短也没变长（素材拉不动了），就别再试第三次。
            break
        edit_list = retried
    return edit_list
