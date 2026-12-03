import itertools
import json
import hashlib
from concurrent.futures import ThreadPoolExecutor
import io
import math
import os
import random
import gc
import subprocess
import sys
import tempfile
import threading
import time
import unicodedata
from contextlib import ExitStack, contextmanager, redirect_stdout
from functools import lru_cache
from typing import Callable, List
from loguru import logger
import numpy as np
from moviepy import (
    AudioArrayClip,
    AudioFileClip,
    ColorClip,
    CompositeAudioClip,
    CompositeVideoClip,
    ImageClip,
    TextClip,
    VideoFileClip,
    afx,
)
from moviepy.video.tools.subtitles import SubtitlesClip
from PIL import Image, ImageColor, ImageDraw, ImageFont, ImageOps

from app.config import config
from app.models import const
from app.models.schema import (
    ImageMotion,
    MaterialInfo,
    VideoAspect,
    VideoConcatMode,
    VideoFitMode,
    VideoParams,
    VideoTransitionMode,
)
from app.services import bgm as bgm_service
from app.services import camera_moves
from app.services import transition_sound as transition_sound_service
from app.services.utils import subtitle_chunking, subtitle_shaping, video_effects
from app.utils import file_security, logging_utils, utils
from app.utils.subtitle_reader import moviepy_subtitles

class SubClippedVideoClip:
    def __init__(
        self,
        file_path,
        start_time=None,
        end_time=None,
        width=None,
        height=None,
        duration=None,
        source_file_path=None,
        transition=None,
        cut_sound=None,
        camera=None,
    ):
        self.file_path = file_path
        self.start_time = start_time
        self.end_time = end_time
        self.width = width
        self.height = height
        self.source_file_path = source_file_path or file_path
        # 这一段自己挑的转场。None 表示"跟整条片子一样"——自动切片那条路上
        # 每一段都是 None，所以一键出片的结果一个字节都不会变。
        self.transition = transition
        # 切到这一段时响的那一声。None 同样是"跟整条片子一样"，"none" 是
        # "这一刀不要响"。
        self.cut_sound = cut_sound
        # A camera move on this scene (``camera_moves``); None is none.
        self.camera = camera
        if duration is None:
            self.duration = end_time - start_time
        else:
            self.duration = duration

    def __str__(self):
        return f"SubClippedVideoClip(file_path={self.file_path}, start_time={self.start_time}, end_time={self.end_time}, duration={self.duration}, width={self.width}, height={self.height})"


audio_codec = "aac"
# Docker 里的 ffmpeg/AAC 组合在默认配置下更容易出现音频质量波动，
# 这里显式抬高音频码率，避免成片阶段因为默认值过低而引入明显失真。
audio_bitrate = "192k"
fps = 30
# FFmpeg 按帧率拼接/转码时，最终时长可能比 MoviePy 读到的理论时长短几十毫秒。
# 这里给视频素材多留一个很小的安全余量，避免音频末尾因为帧舍入出现黑屏、
# 卡顿或最后一小段旁白没有画面的情况。
_VIDEO_DURATION_SAFETY_MARGIN = 0.1
_MIN_MATERIAL_DIMENSION = 480
# 消息类应用和部分编码器会把画面尺寸向下取整，例如 WhatsApp 会把 9:16 的
# 素材压成 478x850，比 480 少两个像素。直接按 480 硬卡会让这类素材全部被
# 丢弃，最终以 "no valid materials found" 整体失败。这里留一个很小的容差，
# 既能放行仅仅因为取整而略低于阈值的素材，也仍然能挡住真正的低清素材。
_MIN_DIMENSION_TOLERANCE = 10
# 默认串行处理片段，避免旧用户升级后 CPU 和内存占用突然增加。
# 需要加速时可自行提高并发数，但每路都会启动独立的编码任务。
_CLIP_PROCESSING_CONCURRENCY = 1


def _get_clip_processing_concurrency() -> int:
    try:
        concurrency = int(config.app.get("video_clip_concurrency", _CLIP_PROCESSING_CONCURRENCY))
    except (TypeError, ValueError):
        concurrency = _CLIP_PROCESSING_CONCURRENCY
    return max(1, min(8, concurrency))
_DEFAULT_VIDEO_CODEC = "libx264"
# ffmpeg 串联片段期间没有阶段日志，`subprocess.run` 又阻塞到进程退出，耗时拼接在
# 日志上表现为“无输出”。这里按间隔记录存活信息，便于区分编码中与已经卡死。
_FFMPEG_CONCAT_HEARTBEAT_SECONDS = 30.0
# MoviePy 写出最终成片时同样没有任何日志，一分钟的竖屏视频在 CPU 上要编码数
# 分钟。沿用拼接阶段的做法，按间隔记录存活信息。
_STAGE_HEARTBEAT_SECONDS = 30.0
_DEFAULT_FFMPEG_CONCAT_TIMEOUT_SECONDS = 3600
_SUBTITLE_SPRING_DURATION_SECONDS = 0.18
_MIN_SUBTITLE_SPRING_SCALE = 0.05
_MAX_SUBTITLE_SPRING_SCALE = 1.35
_SUPPORTED_VIDEO_CODECS = (
    "libx264",
    "h264_nvenc",
    "h264_amf",
    "h264_qsv",
    "h264_mf",
    "h264_videotoolbox",
)
_runtime_disabled_video_codecs = set()
# MoviePy pipes sRGB frames, and ffmpeg's default RGB→YUV matrix is BT.601 with no color tags,
# while players and YouTube decode untagged HD as BT.709 and shift the colors. Convert with the
# BT.709 matrix and tag the stream; setparams writes the tags the -color_* flags alone do not.
# The pixel format stays the encoder's choice: MoviePy leaves odd-sized frames to libx264.
_BT709_VIDEO_FILTER = (
    "scale=out_color_matrix=bt709:out_range=tv,"
    "setparams=color_primaries=bt709:color_trc=bt709:colorspace=bt709:range=tv"
)
_BT709_FFMPEG_PARAMS = ["-vf", _BT709_VIDEO_FILTER]


def _get_subtitle_spring_scale(time_seconds: float, duration_seconds: float) -> float:
    """返回字幕弹跳动画在指定时间点使用的缩放比例。"""
    if duration_seconds <= 0 or time_seconds >= duration_seconds:
        return 1.0

    progress = max(0.0, min(time_seconds / duration_seconds, 1.0))
    scale = 1.0 - math.exp(-6.0 * progress) * math.cos(2.5 * math.pi * progress)
    return max(
        _MIN_SUBTITLE_SPRING_SCALE,
        min(scale, _MAX_SUBTITLE_SPRING_SCALE),
    )


def _scale_subtitle_frame_on_canvas(frame: np.ndarray, scale: float) -> np.ndarray:
    """
    在保持画布尺寸不变的前提下，围绕中心缩放字幕画面或透明蒙版。

    MoviePy 将字幕颜色帧和透明蒙版分开保存。弹跳动画必须对二者使用完全
    相同的缩放与裁剪，否则动画首帧会把透明区域当成黑色文字轮廓合成到视频
    上。二维数组表示取值为 0～1 的蒙版，三维数组表示 RGB/RGBA 颜色帧。
    """
    if frame.ndim not in (2, 3):
        raise ValueError("subtitle frame must be a 2D mask or 3D color frame")

    height, width = frame.shape[:2]
    scaled_width = max(1, int(round(width * scale)))
    scaled_height = max(1, int(round(height * scale)))
    offset = ((width - scaled_width) // 2, (height - scaled_height) // 2)

    if frame.ndim == 2:
        # MoviePy 蒙版使用 0～1 浮点数，Pillow 的 L 模式使用 0～255；转换后
        # 再恢复原始类型和范围，确保 CompositeVideoClip 的透明度语义不变。
        mask_image = Image.fromarray(
            np.clip(frame * 255.0, 0, 255).astype(np.uint8)
        )
        resized_mask = mask_image.resize(
            (scaled_width, scaled_height),
            Image.Resampling.BILINEAR,
        )
        mask_canvas = Image.new("L", (width, height), 0)
        mask_canvas.paste(resized_mask, offset)
        return (np.asarray(mask_canvas) / 255.0).astype(frame.dtype, copy=False)

    if frame.shape[2] not in (3, 4):
        raise ValueError("subtitle color frame must use RGB or RGBA channels")
    color_image = Image.fromarray(frame)
    resized_color = color_image.resize(
        (scaled_width, scaled_height),
        Image.Resampling.BILINEAR,
    )
    background = (0, 0, 0, 0) if frame.shape[2] == 4 else (0, 0, 0)
    color_canvas = Image.new(color_image.mode, (width, height), background)
    color_canvas.paste(resized_color, offset)
    return np.asarray(color_canvas).astype(frame.dtype, copy=False)


def _apply_subtitle_spring_animation(clip, subtitle_duration: float):
    """同时缩放字幕颜色帧与蒙版，避免弹跳动画出现黑色首帧。"""
    animation_duration = min(
        _SUBTITLE_SPRING_DURATION_SECONDS,
        max(0.0, subtitle_duration),
    )
    if animation_duration <= 0:
        return clip

    def transform_frame(get_frame, time_seconds):
        frame = get_frame(time_seconds)
        scale = _get_subtitle_spring_scale(time_seconds, animation_duration)
        if scale == 1.0:
            return frame
        return _scale_subtitle_frame_on_canvas(frame, scale)

    # apply_to=["mask"] 是修复的关键：MoviePy 默认只处理颜色帧，旧实现因此
    # 在每条字幕出现时短暂保留原尺寸蒙版，并显示黑色文字轮廓。
    return clip.transform(transform_frame, apply_to=["mask"])


def _get_required_video_duration(audio_duration: float) -> float:
    """
    返回视频素材拼接的目标时长。

    使用场景：合成视频时需要素材时长覆盖旁白音频。只做到“刚好等于”
    音频时长时，FFmpeg 可能因为帧率舍入让最终视频略短，因此统一加一个
    轻量余量。函数独立出来，便于测试和后续按实际反馈调整余量大小。
    """
    return max(0.0, float(audio_duration) + _VIDEO_DURATION_SAFETY_MARGIN)


def is_material_resolution_acceptable(width: int, height: int) -> bool:
    """
    判断素材分辨率是否足够用于合成。

    标称最小值是 480x480，但允许比它低 `_MIN_DIMENSION_TOLERANCE` 个像素，
    以兼容编码器/消息应用向下取整导致的尺寸（例如 WhatsApp 的 478x850）。
    """
    min_dimension = _MIN_MATERIAL_DIMENSION - _MIN_DIMENSION_TOLERANCE
    return width >= min_dimension and height >= min_dimension


def _prioritize_unique_source_clips(
    subclipped_items: List[SubClippedVideoClip],
    concat_mode: VideoConcatMode,
    source_usage: dict[str, int] | None = None,
    source_groups: dict[str, str] | None = None,
) -> List[SubClippedVideoClip]:
    """
    优先让每个源素材只出现一次，降低成片里同一素材反复出现的概率。

    线上素材经常会遇到“一个长视频被切成多个短片段”的情况。旧逻辑在
    random 模式下直接打乱所有短片段，导致同一个源视频的多个切片可能
    分布在开头和中间，用户会感知为素材重复。本函数只调整片段顺序：
    先放每个源文件里最长的一个片段，剩余片段作为兜底；当素材总时长不足时，
    仍然允许后续片段补齐音频长度，避免破坏视频生成成功率。优先选择最长
    片段是为了避免随机选中视频尾部的零碎短片段，导致明明有足够素材却过早复用。
    """
    if not subclipped_items:
        return []

    concat_mode_value = getattr(concat_mode, "value", concat_mode)
    if concat_mode_value != VideoConcatMode.random.value:
        if source_usage is None:
            return subclipped_items
        if not source_groups:
            return sorted(
                subclipped_items,
                key=lambda item: source_usage.get(item.source_file_path, 0),
            )
        # Keep keyword rounds in order while rotating candidates within each keyword.
        groups = {}
        for item in subclipped_items:
            key = source_groups.get(item.source_file_path, item.source_file_path)
            groups.setdefault(key, []).append(item)
        for items in groups.values():
            items.sort(key=lambda item: source_usage.get(item.source_file_path, 0))
        return [
            item
            for row in itertools.zip_longest(*groups.values())
            for item in row
            if item is not None
        ]

    grouped_items: dict[str, list[SubClippedVideoClip]] = {}
    for item in subclipped_items:
        grouped_items.setdefault(item.source_file_path, []).append(item)

    primary_items = []
    overflow_items = []
    for items in grouped_items.values():
        primary_item = max(items, key=lambda item: item.duration)
        primary_items.append(primary_item)
        overflow_items.extend(item for item in items if item is not primary_item)

    random.shuffle(primary_items)
    random.shuffle(overflow_items)
    if source_usage is not None:
        # Stable sorting retains randomness among equally used sources.
        primary_items.sort(key=lambda item: source_usage.get(item.source_file_path, 0))
        overflow_items.sort(key=lambda item: source_usage.get(item.source_file_path, 0))
    logger.info(
        "prioritized unique video materials, "
        f"sources: {len(grouped_items)}, "
        f"primary clips: {len(primary_items)}, "
        f"fallback clips: {len(overflow_items)}"
    )
    return primary_items + overflow_items


def get_ffmpeg_binary():
    """
    兼容历史上直接从 video 服务读取 FFmpeg 路径的调用方。

    真正的解析逻辑已经抽到 `app.utils.utils.get_ffmpeg_binary()`，视频、语音
    和后续新增链路都应复用同一套优先级；这里保留薄包装，避免外部脚本或
    旧测试直接导入 `app.services.video.get_ffmpeg_binary` 时出现 AttributeError。
    """
    return utils.get_ffmpeg_binary()


def _get_configured_video_codec() -> str:
    """
    读取用户配置的视频编码器。

    该配置面向高级用户，用于尝试启用 NVENC/AMF/QSV/VideoToolbox 等硬件
    编码。这里刻意只允许固定白名单，避免开放任意 FFmpeg 参数后，用户填错
    参数导致输出格式不可控，甚至让生成任务在后续阶段才失败。
    """
    configured_codec = str(
        config.app.get("video_codec", _DEFAULT_VIDEO_CODEC) or _DEFAULT_VIDEO_CODEC
    ).strip()
    if configured_codec not in _SUPPORTED_VIDEO_CODECS:
        logger.warning(
            f"unsupported video codec configured: {configured_codec}, "
            f"fallback to {_DEFAULT_VIDEO_CODEC}"
        )
        return _DEFAULT_VIDEO_CODEC
    return configured_codec


@lru_cache(maxsize=16)
def _ffmpeg_encoder_exists(ffmpeg_binary: str, codec: str) -> bool:
    """
    检查当前 FFmpeg 是否声明支持指定编码器。

    这只能证明 FFmpeg 编译时包含该 encoder，不能证明当前机器硬件和驱动
    一定可用。因此实际编码失败时仍会再回退到 libx264。
    """
    try:
        result = subprocess.run(
            [ffmpeg_binary, "-hide_banner", "-encoders"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
            timeout=10,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        logger.warning(
            "failed to inspect ffmpeg encoders, "
            f"fallback to {_DEFAULT_VIDEO_CODEC}: {str(exc)}"
        )
        return False

    if result.returncode != 0:
        logger.warning(
            "failed to inspect ffmpeg encoders, "
            f"fallback to {_DEFAULT_VIDEO_CODEC}: {(result.stderr or result.stdout or '').strip()}"
        )
        return False
    return codec in result.stdout


def _get_effective_video_codec(preferred_codec: str | None = None) -> str:
    """
    返回本次实际使用的视频编码器。

    用户选择硬件编码器时，先做 FFmpeg encoder 列表检测；如果本进程里已经
    实际编码失败过，也直接回退，避免一个任务里每个片段都重复失败。
    """
    selected_codec = preferred_codec or _get_configured_video_codec()
    if selected_codec == _DEFAULT_VIDEO_CODEC:
        return _DEFAULT_VIDEO_CODEC

    if selected_codec in _runtime_disabled_video_codecs:
        logger.warning(
            f"video codec {selected_codec} was disabled after a runtime failure, "
            f"fallback to {_DEFAULT_VIDEO_CODEC}"
        )
        return _DEFAULT_VIDEO_CODEC

    ffmpeg_binary = utils.get_ffmpeg_binary()
    if not _ffmpeg_encoder_exists(ffmpeg_binary, selected_codec):
        logger.warning(
            f"ffmpeg encoder {selected_codec} is not available, "
            f"fallback to {_DEFAULT_VIDEO_CODEC}"
        )
        return _DEFAULT_VIDEO_CODEC

    return selected_codec


def _disable_runtime_video_codec(codec: str, reason: str):
    if codec == _DEFAULT_VIDEO_CODEC:
        return
    _runtime_disabled_video_codecs.add(codec)
    logger.warning(
        f"video codec {codec} failed, fallback to {_DEFAULT_VIDEO_CODEC}. "
        f"reason: {reason}"
    )


def _get_temp_audio_dir(output_dir: str) -> str:
    """
    Return the directory to use for MoviePy's temporary audio file.

    On Windows, Windows Defender can lock files written to the task output
    directory while scanning them, causing MoviePy to fail with a
    PermissionError (WinError 32) on the TEMP_MPY_wvf_snd temp file and
    leaving the final MP4 at 0 bytes.  Using the system temp directory
    sidesteps the scan without changing behaviour on other platforms.

    On Linux/macOS/Docker the output directory is returned unchanged so
    existing behaviour is preserved.
    """
    if sys.platform == "win32":
        return tempfile.gettempdir()
    return output_dir


def _fallback_write_videofile(clip, output_file: str, failed_codec: str, reason: str, **kwargs):
    """
    硬件编码失败后用 libx264 重试，只有重试成功才禁用该硬件编码器。

    Windows 上 FFmpeg 失败原因比较复杂：可能是显卡/驱动不支持，也可能是输出
    文件被占用、目录权限、杀软拦截等通用 IO 问题。只有 libx264 能成功写出时，
    才能判断原始失败大概率来自硬件编码器本身，避免误伤后续任务。
    """
    clip.write_videofile(output_file, codec=_DEFAULT_VIDEO_CODEC, **kwargs)
    _disable_runtime_video_codec(failed_codec, reason)
    return _DEFAULT_VIDEO_CODEC


def _write_videofile_with_codec_fallback(
    clip, output_file: str, codec: str, atomic_output: bool = False, **kwargs
):
    """
    使用指定编码器写出视频，失败时自动用 libx264 重试一次。

    硬件编码器是否可用不仅取决于 FFmpeg，还取决于显卡、驱动和当前运行环境。
    生成任务不能因为高级编码器不可用而整体失败，所以这里把回退集中处理。
    """
    kwargs.setdefault("ffmpeg_params", _BT709_FFMPEG_PARAMS)
    if atomic_output:
        # Final videos can be downloaded by path while they are being rendered.
        # Keep both failed encodes and in-progress writes away from that path.
        output_dir = os.path.dirname(os.path.abspath(output_file))
        descriptor, temp_output = tempfile.mkstemp(
            prefix=f".{os.path.basename(output_file)}.",
            suffix=os.path.splitext(output_file)[1] or ".mp4",
            dir=output_dir,
        )
        os.close(descriptor)
        os.unlink(temp_output)
        try:
            used_codec = _write_videofile_with_codec_fallback(
                clip, temp_output, codec, **kwargs
            )
            os.replace(temp_output, output_file)
            return used_codec
        finally:
            try:
                os.unlink(temp_output)
            except FileNotFoundError:
                pass
            except OSError as exc:
                logger.warning(
                    f"failed to remove temporary final video: {temp_output}, "
                    f"error: {exc}"
                )

    effective_codec = _get_effective_video_codec(codec)
    try:
        clip.write_videofile(output_file, codec=effective_codec, **kwargs)
        return effective_codec
    except Exception as exc:
        if effective_codec == _DEFAULT_VIDEO_CODEC:
            raise
        return _fallback_write_videofile(
            clip,
            output_file,
            failed_codec=effective_codec,
            reason=str(exc),
            **kwargs,
        )


def _escape_ffmpeg_concat_path(file_path: str) -> str:
    # concat demuxer 使用单引号包裹路径，路径中的单引号需要先转义。
    return file_path.replace("'", "'\\''")


def _format_ffmpeg_concat_path(file_path: str) -> str:
    """
    生成 concat demuxer 文件列表中的路径。

    FFmpeg 官方文档要求 concat list 中的特殊字符和空格需要转义；Windows
    绝对路径里的反斜杠也容易被解析成转义字符。这里统一转成正斜杠形式，
    让 `C:\\Users\\...` 变成 `C:/Users/...`，再处理单引号，兼容 macOS/Linux。
    """
    absolute_path = os.path.abspath(file_path)
    # Normalize the native separator only. A backslash can be a literal
    # component of a valid POSIX path and must still identify the same file.
    return _escape_ffmpeg_concat_path(absolute_path.replace(os.sep, "/"))


def _describe_concat_output_progress(output_file: str) -> str:
    """返回输出文件当前大小的可读描述，用于拼接心跳日志。"""
    try:
        size = os.path.getsize(output_file)
    except OSError:
        # 输出文件尚未创建时同样要安全降级，不能影响拼接本身。
        return "output size not available"
    return f"output size: {size / (1024 * 1024):.2f} MB"


@contextmanager
def _stage_heartbeat(description: str):
    """
    在一个没有自身日志的耗时阶段期间，按间隔记录存活日志。

    心跳线程绑定到进入该阶段的线程，日志才会出现在所属任务的 WebUI 面板。
    阶段结束或抛出异常时停止并等待心跳线程退出，避免阶段已经结束后仍然
    写出“still running”。
    """
    started_at = time.monotonic()
    stop_event = threading.Event()

    def log_heartbeat() -> None:
        while not stop_event.wait(_STAGE_HEARTBEAT_SECONDS):
            logger.info(
                f"{description} still running: "
                f"elapsed={time.monotonic() - started_at:.0f}s"
            )

    reporter = threading.Thread(
        target=logging_utils.bind_log_scope(log_heartbeat), daemon=True
    )
    reporter.start()
    try:
        yield
    finally:
        stop_event.set()
        reporter.join(timeout=1)


def _report_clip_progress(
    progress_callback: Callable[[float], None] | None,
    covered_duration: float,
    required_duration: float,
) -> None:
    """把已覆盖的成片时长换算成 0~1 的比例并通知调用方。"""
    if progress_callback is None:
        return
    fraction = 1.0
    if required_duration > 0:
        fraction = min(1.0, covered_duration / required_duration)
    try:
        progress_callback(fraction)
    except Exception as exc:
        # 进度只是展示信息。回调失败（例如状态后端暂时不可用）不能让已经
        # 处理好的片段作废。
        logger.warning(
            "failed to report clip processing progress: "
            f"error={type(exc).__name__}, detail={exc}"
        )


def _run_concat_with_heartbeat(command: list[str], output_file: str):
    """
    阻塞等待 ffmpeg 完成，期间按间隔记录存活日志。

    ffmpeg 串联片段时没有阶段日志，`subprocess.run` 又把输出缓冲到进程退出，耗时拼接
    在日志上表现为“无输出”。记录已等待时长与输出文件大小，便于区分仍在编码与已经卡死。
    """
    started_at = time.monotonic()
    stop_event = threading.Event()

    def log_heartbeat() -> None:
        while not stop_event.wait(_FFMPEG_CONCAT_HEARTBEAT_SECONDS):
            logger.info(
                "ffmpeg concat still running: "
                f"elapsed={time.monotonic() - started_at:.0f}s, "
                f"{_describe_concat_output_progress(output_file)}"
            )

    reporter = threading.Thread(
        target=logging_utils.bind_log_scope(log_heartbeat), daemon=True
    )
    reporter.start()
    try:
        configured_timeout = config.app.get(
            "ffmpeg_concat_timeout_seconds", _DEFAULT_FFMPEG_CONCAT_TIMEOUT_SECONDS
        )
        try:
            timeout_seconds = float(configured_timeout)
        except (TypeError, ValueError) as exc:
            raise ValueError("ffmpeg_concat_timeout_seconds must be positive") from exc
        if (
            isinstance(configured_timeout, bool)
            or not math.isfinite(timeout_seconds)
            or timeout_seconds <= 0
        ):
            raise ValueError("ffmpeg_concat_timeout_seconds must be positive")

        try:
            # subprocess.run kills and waits for FFmpeg on timeout, so a stalled
            # encoder cannot leave an orphaned child or a permanently active task.
            return subprocess.run(
                command,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                check=False,
                timeout=timeout_seconds,
            )
        except subprocess.TimeoutExpired as exc:
            raise TimeoutError(
                f"ffmpeg concat exceeded {timeout_seconds:g} seconds"
            ) from exc
    finally:
        stop_event.set()


def concat_video_clips_with_ffmpeg(
    clip_files: List[str],
    output_file: str,
    threads: int,
    output_dir: str,
    max_duration: float | None = None,
):
    # Separate renders may share a directory. Each FFmpeg process must keep its
    # own manifest until all codec attempts finish, without overwriting or
    # deleting another render's list.
    concat_list_file = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", prefix="ffmpeg-concat-", suffix=".txt",
            dir=output_dir, delete=False,
        ) as fp:
            concat_list_file = fp.name
            for clip_file in clip_files:
                fp.write(f"file '{_format_ffmpeg_concat_path(clip_file)}'\n")
    except Exception:
        if concat_list_file:
            delete_files(concat_list_file)
        raise

    staged_output = None

    def build_command(codec: str) -> list[str]:
        command = [
            utils.get_ffmpeg_binary(),
            # Otherwise FFmpeg reads keys from the console it inherits: "q"
            # ends the video early and "c" waits for Enter.
            "-nostdin",
            "-y",
            "-f",
            "concat",
            "-safe",
            "0",
            "-i",
            concat_list_file,
            "-c:v",
            codec,
            "-threads",
            str(threads or 2),
            "-vf",
            _BT709_VIDEO_FILTER,
            "-pix_fmt",
            "yuv420p",
        ]
        if max_duration is not None and max_duration > 0:
            command.extend(["-t", f"{max_duration:.3f}"])
        command.append(staged_output)
        return command

    def run_concat(codec: str):
        command = build_command(codec)
        # 使用 ffmpeg 只做一次串联与编码，避免 MoviePy 逐段合并时反复重编码，
        # 从而降低画质劣化与颜色偏移风险。阻塞等待期间由心跳日志体现任务仍在运行。
        result = _run_concat_with_heartbeat(command, staged_output)
        if result.returncode != 0:
            error_message = (result.stderr or result.stdout or "").strip()
            raise RuntimeError(error_message or "ffmpeg concat failed")
        return codec

    try:
        descriptor, staged_output = tempfile.mkstemp(
            prefix=".ffmpeg-concat-",
            suffix=os.path.splitext(output_file)[1] or ".mp4",
            dir=os.path.dirname(os.path.abspath(output_file)),
        )
        os.close(descriptor)
        effective_codec = _get_effective_video_codec()
        try:
            result_codec = run_concat(effective_codec)
        except TimeoutError:
            # A hung encoder is not evidence that another codec will work. Do
            # not spend a second timeout period retrying the same input.
            raise
        except Exception as exc:
            if effective_codec == _DEFAULT_VIDEO_CODEC:
                raise
            result_codec = run_concat(_DEFAULT_VIDEO_CODEC)
            _disable_runtime_video_codec(effective_codec, str(exc))
        # Failed attempts and in-progress output stay private until FFmpeg has
        # finished. Publication errors must not trigger another codec attempt.
        if os.path.getsize(staged_output) == 0:
            raise RuntimeError("ffmpeg concat produced no output")
        os.replace(staged_output, output_file)
        return result_codec
    finally:
        delete_files([concat_list_file, staged_output])


# 叠化多长；一张滤镜图里最多接几段。145 段塞进一张图，ffmpeg 要同时开 145 个
# 解码器——实测会慢到像卡死，而且有一段只剩一个输入时还会直接报错。
_CROSSFADE_SECONDS = 0.5
_CROSSFADE_CHUNK = 12


def crossfade_seconds(before: float, after: float) -> float:
    """这两段之间叠多久：半秒，但不超过任何一段的一小半。"""
    return max(0.0, min(_CROSSFADE_SECONDS, 0.45 * float(before), 0.45 * float(after)))


def _crossfade_graph(pieces: List[tuple], keep_tail: bool) -> tuple[str, str]:
    """把几段接起来的滤镜图，返回 ``(图, 输出标签)``。

    每一段是 ``(文件, 它在成片里占多久, 它和下一段叠多久)``。叠化要求前一段
    比它占的时间多出一截尾巴：文件里有就用文件里的，没有就把最后一帧定住补
    上（``tpad``）——一张慢慢推的图在半秒的叠化里停住，看不出来。

    叠化从"下一段本来该开始的那一刻"开始，所以每一刀的时刻和硬切时一模一样，
    旁白、字幕、转场音效都不用跟着挪。
    """
    parts: List[str] = []
    for index, (_, seconds, fade) in enumerate(pieces):
        last = index == len(pieces) - 1
        tail = fade if (not last or keep_tail) else 0.0
        parts.append(
            f"[{index}:v]fps={fps},format=yuv420p,settb=AVTB,"
            f"tpad=stop_mode=clone:stop_duration={tail + 0.2:.3f},"
            f"trim=duration={seconds + tail:.4f},setpts=PTS-STARTPTS[c{index}]"
        )
    previous, elapsed = "[c0]", 0.0
    for index in range(1, len(pieces)):
        elapsed += pieces[index - 1][1]
        fade = pieces[index - 1][2]
        if fade > 0:
            parts.append(
                f"{previous}[c{index}]xfade=transition=fade:duration={fade:.4f}:"
                f"offset={elapsed:.4f}[v{index}]"
            )
        else:
            parts.append(f"{previous}[c{index}]concat=n=2:v=1:a=0[v{index}]")
        previous = f"[v{index}]"
    return ";".join(parts), previous


def crossfade_video_clips_with_ffmpeg(
    pieces: List[tuple],
    output_file: str,
    threads: int,
    output_dir: str,
    max_duration: float | None = None,
):
    """把片段接成一条，相邻两段之间按各自的设置叠化或硬切。

    ``pieces`` 是 ``[(文件, 秒数, 和下一段叠多久)]``。一次最多接
    ``_CROSSFADE_CHUNK`` 段，接出来的中间文件再同样地接，直到只剩一条。
    中间文件带着它最后一段的那截尾巴，所以块与块之间照样能叠。

    Joins the clips with a dissolve (or a hard cut) at each boundary, at most
    ``_CROSSFADE_CHUNK`` inputs per filter graph; the intermediate files are
    joined the same way until one remains.
    """
    work = [(str(file), float(seconds), float(fade)) for file, seconds, fade in pieces]
    intermediates: List[str] = []
    staged_output = None

    def join(chunk: List[tuple], target: str, *, final: bool) -> None:
        graph, label = _crossfade_graph(chunk, keep_tail=not final)
        command = [utils.get_ffmpeg_binary(), "-nostdin", "-y"]
        for file, _, _ in chunk:
            command += ["-i", file]
        if final:
            graph += f";{label}{_BT709_VIDEO_FILTER}[out]"
            label = "[out]"
        command += [
            "-filter_complex", graph, "-map", label, "-an",
            "-c:v", _DEFAULT_VIDEO_CODEC, "-preset", "veryfast",
            # 中间文件还要再编码一两遍，所以压得轻一些。
            "-crf", "16" if final else "14",
            "-threads", str(threads or 2), "-pix_fmt", "yuv420p",
        ]
        if final and max_duration is not None and max_duration > 0:
            command += ["-t", f"{max_duration:.3f}"]
        command.append(target)
        result = _run_concat_with_heartbeat(command, target)
        if result.returncode != 0:
            error_message = (result.stderr or result.stdout or "").strip()
            raise RuntimeError(error_message[-1500:] or "ffmpeg crossfade failed")

    try:
        while len(work) > _CROSSFADE_CHUNK:
            merged: List[tuple] = []
            for at in range(0, len(work), _CROSSFADE_CHUNK):
                chunk = work[at:at + _CROSSFADE_CHUNK]
                if len(chunk) == 1:
                    merged.append(chunk[0])
                    continue
                descriptor, target = tempfile.mkstemp(
                    prefix=".ffmpeg-crossfade-", suffix=".mp4", dir=output_dir or ".")
                os.close(descriptor)
                intermediates.append(target)
                join(chunk, target, final=False)
                merged.append((target, sum(piece[1] for piece in chunk), chunk[-1][2]))
            work = merged
        descriptor, staged_output = tempfile.mkstemp(
            prefix=".ffmpeg-crossfade-",
            suffix=os.path.splitext(output_file)[1] or ".mp4",
            dir=os.path.dirname(os.path.abspath(output_file)),
        )
        os.close(descriptor)
        join(work, staged_output, final=True)
        if os.path.getsize(staged_output) == 0:
            raise RuntimeError("ffmpeg crossfade produced no output")
        os.replace(staged_output, output_file)
        staged_output = None
    finally:
        delete_files([*intermediates, *([staged_output] if staged_output else [])])


def _sanitize_image_file(image_path: str) -> str:
    # 某些本地图片虽然能被 Pillow 打开，但会因为损坏的 EXIF/eXIf 元数据导致
    # ImageClip 在解析阶段直接抛异常。这里重新导出一份“干净图片”，把坏元数据剥离掉。
    # Bound the intermediate basename while retaining complete source identity.
    # Different extensions must not overwrite pixels, and valid long filenames
    # must not exceed the filesystem's component limit after adding a suffix.
    source_digest = hashlib.sha256(os.fsencode(os.path.abspath(image_path)))

    temp_path = ""
    try:
        with Image.open(image_path) as image:
            with ImageOps.exif_transpose(image) as upright:
                upright.load()
                # Strip metadata after applying the camera's orientation.
                # Palette transparency belongs to pixels, not removable metadata.
                mode = "RGBA" if "A" in upright.getbands() or "transparency" in upright.info else "RGB"
                if upright.mode in {"I;16", "I;16B", "I;16L"}:
                    # 16-bit grayscale samples span0..65535; an RGB cast either
                    # clips them to white or wraps when MoviePy encodes them.
                    with upright.convert("I").point(lambda value: value / 257 + 0.5) as byte_range:
                        cleaned_image = byte_range.convert(mode)
                else:
                    cleaned_image = upright.convert(mode)
                cleaned_image.info.clear()
                source_digest.update(str(cleaned_image.size).encode())
                source_digest.update(cleaned_image.mode.encode())
                source_digest.update(cleaned_image.tobytes())
                sanitized_path = os.path.join(
                    os.path.dirname(image_path),
                    f"{source_digest.hexdigest()}.sanitized.png",
                )
                descriptor, temp_path = tempfile.mkstemp(
                    prefix=".image-sanitize-", suffix=".png",
                    dir=os.path.dirname(os.path.abspath(sanitized_path)),
                )
                os.close(descriptor)
                cleaned_image.save(temp_path)
                cleaned_image.close()
        os.replace(temp_path, sanitized_path)
        temp_path = ""
    finally:
        if temp_path:
            delete_files(temp_path)

    return sanitized_path


def _open_image_clip_with_fallback(image_path: str):
    # MoviePy does not apply camera EXIF orientation while decoding an image.
    # CMYK JPEG channels must become RGB; LA must become RGBA so MoviePy
    # creates a proper opacity mask rather than treating alpha as a color band.
    # Bilevel pixels must become byte-range RGB rather than bool values0/1.
    # Ordinary RGB inputs retain the direct path.
    try:
        with Image.open(image_path) as image:
            orientation = image.getexif().get(274, 1)
            image_mode = image.mode
    except Exception:
        orientation = 1
        image_mode = None
    if orientation in range(2, 9) or image_mode in {"CMYK", "LA", "1", "I;16", "I;16B", "I;16L"}:
        sanitized_path = _sanitize_image_file(image_path)
        return ImageClip(sanitized_path), sanitized_path

    # 优先直接打开原始图片；如果因为损坏元数据失败，再尝试生成无元数据副本。
    try:
        return ImageClip(image_path), image_path
    except Exception as exc:
        logger.warning(
            f"failed to open image directly, trying sanitized copy: {image_path}, error: {str(exc)}"
        )
        sanitized_path = _sanitize_image_file(image_path)
        return ImageClip(sanitized_path), sanitized_path


_moviepy_reader_open_lock = threading.Lock()


def _open_video_clip_quietly(video_path: str, audio: bool = False) -> VideoFileClip:
    """
    安静地打开视频文件，避免 MoviePy 2.1.x 把 ffmpeg 探测信息直接打印到 stdout。

    背景：
    当前依赖版本的 `FFMPEG_VideoReader` 内部存在 `print(self.infos)` 和
    `print(ffmpeg command)`，读取无音轨的中间视频时会输出
    `audio_found: False`。这只是输入素材 metadata，不代表最终成片没有音频，
    但会误导 WebUI/终端用户以为生成失败。

    实现：
    1. 只在打开 VideoFileClip 的短窗口内重定向 stdout；
    2. 默认 `audio=False`，因为项目视频素材阶段不需要保留素材原声，
       最终音频会在 `generate_video()` 阶段统一挂载；
    3. 如果依赖库确实输出了内容，降级为 debug 日志，便于必要时排查。
    """
    captured_stdout = io.StringIO()
    # redirect_stdout changes process-wide state. Overlapping reader opens can
    # restore each other's capture buffers instead of the original stdout.
    # Serialize this short construction window; clip processing stays parallel.
    with _moviepy_reader_open_lock:
        with redirect_stdout(captured_stdout):
            clip = VideoFileClip(video_path, audio=audio)

    moviepy_stdout = captured_stdout.getvalue().strip()
    if moviepy_stdout:
        logger.debug(
            "suppressed MoviePy video reader stdout for "
            f"{video_path}, chars: {len(moviepy_stdout)}"
        )

    return clip


def close_clip(clip):
    if clip is None:
        return
        
    try:
        # close main resources
        if hasattr(clip, 'reader') and clip.reader is not None:
            clip.reader.close()
            
        # close audio resources
        if hasattr(clip, 'audio') and clip.audio is not None:
            if hasattr(clip.audio, 'reader') and clip.audio.reader is not None:
                clip.audio.reader.close()
            del clip.audio
            
        # close mask resources
        if hasattr(clip, 'mask') and clip.mask is not None:
            if hasattr(clip.mask, 'reader') and clip.mask.reader is not None:
                clip.mask.reader.close()
            del clip.mask
            
        # handle child clips in composite clips
        if hasattr(clip, 'clips') and clip.clips:
            for child_clip in clip.clips:
                if child_clip is not clip:  # avoid possible circular references
                    close_clip(child_clip)
            
        # clear clip list
        if hasattr(clip, 'clips'):
            clip.clips = []
            
    except Exception as e:
        logger.error(f"failed to close clip: {str(e)}")
    
    del clip
    gc.collect()

def delete_files(files: List[str] | str):
    if isinstance(files, str):
        files = [files]

    # 循环补足视频时，同一个临时片段路径会在 FFmpeg 拼接列表中出现多次。
    # 拼接必须保留重复项，但清理只能删除一次；这里按原顺序统一去重，让所有
    # 调用方都获得幂等行为，也避免首次删除成功后连续输出 FileNotFoundError。
    unique_files = dict.fromkeys(file for file in files if file)
    for file in unique_files:
        try:
            os.remove(file)
        except FileNotFoundError:
            # 清理动作允许文件已经不存在，例如 FFmpeg 失败路径或并发清理已经
            # 回收文件；这不是需要用户处理的问题，不应污染生成日志。
            continue
        except OSError as e:
            # 权限、只读文件系统或磁盘异常会留下真实临时文件，保留 warning
            # 便于根据具体路径和系统错误定位环境问题。
            logger.warning(f"failed to delete temporary file {file}: {str(e)}")


def get_bgm_file(bgm_type: str = "random", bgm_file: str = ""):
    if not bgm_type:
        return ""

    if bgm_file:
        try:
            resolved_bgm_file = bgm_service.resolve_bgm_file(bgm_file)
        except ValueError as exc:
            # API 请求里的 bgm_file 来自用户输入，只允许解析到用户 BGM 或内置
            # 歌曲目录，阻止 MoviePy 读取配置、密钥等任意服务器文件。
            logger.warning(
                f"reject unsafe bgm file: {bgm_file}, error: {str(exc)}"
            )
            return ""
        return resolved_bgm_file

    if bgm_type == "random":
        files = bgm_service.list_bgm_files()
        # 当背景音乐目录为空时，直接回退为“不使用 BGM”，避免 random.choice([]) 抛异常。
        if not files:
            logger.warning("no background music files found")
            return ""
        return random.choice(files)

    return ""


def _fit_clip_to_canvas(
    clip,
    *,
    target_width: int,
    target_height: int,
    fit_mode: VideoFitMode | str = VideoFitMode.cover,
):
    """Resize a clip to an exact canvas using cover/crop or contain/letterbox."""
    source_width, source_height = (int(value) for value in clip.size)
    target_width = int(target_width)
    target_height = int(target_height)
    if min(source_width, source_height, target_width, target_height) <= 0:
        raise ValueError(
            "video dimensions must be positive: "
            f"source={source_width}x{source_height}, "
            f"target={target_width}x{target_height}"
        )

    mode = VideoFitMode(fit_mode)
    if (source_width, source_height) == (target_width, target_height):
        return clip

    # Exact aspect-ratio matches do not need either a crop or a background.
    if source_width * target_height == source_height * target_width:
        return clip.resized(new_size=(target_width, target_height))

    width_scale = target_width / source_width
    height_scale = target_height / source_height

    if mode == VideoFitMode.cover:
        # ceil guarantees the resized clip covers the complete canvas despite
        # floating-point rounding. Any excess is removed symmetrically.
        scale_factor = max(width_scale, height_scale)
        resized_width = max(target_width, math.ceil(source_width * scale_factor))
        resized_height = max(target_height, math.ceil(source_height * scale_factor))
        resized_clip = clip.resized(new_size=(resized_width, resized_height))
        crop_x = max(0, (resized_width - target_width) // 2)
        crop_y = max(0, (resized_height - target_height) // 2)
        return resized_clip.cropped(
            x1=crop_x,
            y1=crop_y,
            width=target_width,
            height=target_height,
        )

    # contain preserves the legacy behavior: show the complete source frame,
    # centered over a black canvas when the aspect ratios differ.
    scale_factor = min(width_scale, height_scale)
    resized_width = max(1, min(target_width, int(source_width * scale_factor)))
    resized_height = max(1, min(target_height, int(source_height * scale_factor)))
    background = ColorClip(
        size=(target_width, target_height), color=(0, 0, 0)
    ).with_duration(clip.duration)
    resized_clip = clip.resized(
        new_size=(resized_width, resized_height)
    ).with_position("center")
    return CompositeVideoClip(
        [background, resized_clip], size=(target_width, target_height)
    ).with_duration(clip.duration)


def _subclips_from_edit_list(edit_list: List[dict]) -> List[SubClippedVideoClip]:
    """把时间线剪辑表翻成渲染器的片段列表。

    这里对每一项都重新探测尺寸并校验入出点：剪辑表可能是几小时前存下来的，
    期间用户完全可能在审片界面换掉某个素材。一段读不出来就直接报错点名，
    不跳过——时间线上少一段画面，用户只会以为渲染器吞了它。
    """
    items: List[SubClippedVideoClip] = []
    for position, entry in enumerate(edit_list):
        path = str((entry or {}).get("path") or "").strip()
        if not path:
            raise ValueError(f"edit list entry {position} has no material path")
        clip = None
        try:
            clip = _open_video_clip_quietly(path)
            source_duration = float(clip.duration)
            clip_w, clip_h = clip.size
        except Exception as exc:
            raise ValueError(
                f"edit list entry {position} cannot be read: {path} ({exc})"
            ) from exc
        finally:
            close_clip(clip)

        start_time = max(0.0, float(entry.get("start") or 0.0))
        end_time = entry.get("end")
        end_time = source_duration if end_time is None else float(end_time)
        end_time = min(end_time, source_duration)
        if end_time <= start_time:
            raise ValueError(
                f"edit list entry {position} has an empty range "
                f"({start_time:.2f}s to {end_time:.2f}s of {path})"
            )
        items.append(
            SubClippedVideoClip(
                file_path=path,
                start_time=start_time,
                end_time=end_time,
                width=clip_w,
                height=clip_h,
                source_file_path=path,
                transition=str(entry.get("transition") or "").strip() or None,
                cut_sound=str(entry.get("cut_sound") or "").strip() or None,
                camera=camera_moves.checked(entry.get("camera")),
            )
        )
    return items


# ---------------------------------------------------------------------------
# 处理好的片段留着下次用
#
# 时间线出片时，每一段都要裁剪、缩到成片尺寸、重新编码一遍，一段七八秒，140 段
# 就是二十分钟。可是人在编辑器里通常只改了几段就再出一次片：其余一百多段的
# 素材、入出点、尺寸一个都没变，重新编码出来的还是同样的字节。
#
# 所以把处理好的片段留在任务目录的 ``render-cache`` 里，名字是"决定这一段长
# 什么样的所有东西"的摘要：素材文件（路径、大小、修改时间）、入出点、要不要
# 带叠化的尾巴、变速、成片尺寸和铺法、帧率、编码器。任何一样变了就是另一个
# 名字，于是重新做；都没变，就直接拿上次的文件。
#
# 只有"做出来一定一样"的才留：带随机方向的滑入、随机挑的转场每次出来都不同，
# 那些不进缓存。一键出片那条路（自动切片、随机排序）也不进。
#
# 每次出片成功之后，把这一次没用到的旧文件删掉：留着的始终只是"这条片子现在
# 这一版"用到的那些，不会越攒越多。
#
# Processed clips are kept in ``<task>/render-cache`` and reused when nothing
# that decides their content has changed, so a second render after editing a
# few scenes only re-encodes those scenes.
# ---------------------------------------------------------------------------
_CLIP_CACHE_DIR = "render-cache"
# 处理片段的方式变了（会让同样的输入做出不同的结果）就加一。
_CLIP_CACHE_VERSION = 1


def _clip_cache_key(source_path: str, **decides) -> str:
    """这一段处理出来长什么样，由哪些东西决定：它们的摘要。素材不在就是空串。"""
    try:
        stat = os.stat(source_path)
    except OSError:
        return ""
    described = {
        "version": _CLIP_CACHE_VERSION,
        "source": os.path.normcase(os.path.abspath(source_path)),
        "size": int(stat.st_size),
        "modified": int(stat.st_mtime_ns),
        **decides,
    }
    return hashlib.sha256(
        json.dumps(described, sort_keys=True, default=str).encode("utf-8")
    ).hexdigest()


def _cached_clip(cache_dir: str, key: str) -> dict | None:
    """上次处理好的这一段：``{"path", "duration", "width", "height"}``，没有是 None。"""
    if not key:
        return None
    clip_path = os.path.join(cache_dir, f"{key}.mp4")
    try:
        with open(os.path.join(cache_dir, f"{key}.json"), encoding="utf-8") as handle:
            noted = json.load(handle)
        duration = float(noted["duration"])
    except (OSError, ValueError, KeyError, TypeError):
        return None
    # 写到一半被打断的文件不能交给拼接：真打开一次确认它解得出来。
    if duration <= 0 or not _rendered_clip_is_usable(clip_path):
        return None
    return {
        "path": clip_path, "duration": duration,
        "width": noted.get("width"), "height": noted.get("height"),
    }


def _keep_clip(cache_dir: str, key: str, clip_file: str, duration: float,
               width, height) -> str:
    """把刚处理好的这一段挪进缓存，返回它的新位置。挪不了就原地用，不算错。"""
    if not key:
        return clip_file
    kept = os.path.join(cache_dir, f"{key}.mp4")
    try:
        os.makedirs(cache_dir, exist_ok=True)
        os.replace(clip_file, kept)
    except OSError as exc:
        logger.warning(f"a processed clip could not be kept for the next render: {exc}")
        return clip_file
    try:
        note = os.path.join(cache_dir, f"{key}.json")
        partial = f"{note}.{os.getpid()}.{threading.get_ident()}.part"
        with open(partial, "w", encoding="utf-8") as handle:
            json.dump({"duration": duration, "width": width, "height": height}, handle)
        os.replace(partial, note)
    except OSError as exc:
        # 没有这张小纸条，下次就认不出它：这一次照用，下次重做。
        logger.warning(f"a processed clip could not be noted for the next render: {exc}")
    return kept


def _prune_clip_cache(cache_dir: str, used: List[str]) -> None:
    """这一次出片没用到的旧片段删掉。"""
    keep = {os.path.splitext(os.path.basename(path))[0] for path in used}
    try:
        names = os.listdir(cache_dir)
    except OSError:
        return
    stale = [
        os.path.join(cache_dir, name) for name in names
        if name.split(".", 1)[0] not in keep
    ]
    if stale:
        delete_files(stale)
        logger.info(f"removed {len(stale)} processed clip files no longer in the timeline")


def _in_clip_cache(path: str) -> bool:
    return os.path.basename(os.path.dirname(os.path.abspath(path))) == _CLIP_CACHE_DIR


def combine_videos(
    combined_video_path: str,
    video_paths: List[str],
    audio_file: str,
    video_aspect: VideoAspect = VideoAspect.portrait,
    video_concat_mode: VideoConcatMode = VideoConcatMode.random,
    video_transition_mode: VideoTransitionMode = None,
    max_clip_duration: int = 5,
    threads: int = 2,
    clip_speed: float = 1.0,
    video_fit_mode: VideoFitMode = VideoFitMode.cover,
    source_usage: dict[str, int] | None = None,
    source_groups: dict[str, str] | None = None,
    used_video_paths: List[str] | None = None,
    clip_boundaries: List[float] | None = None,
    clip_cut_sounds: List[str] | None = None,
    progress_callback: Callable[[float], None] | None = None,
    edit_list: List[dict] | None = None,
) -> str:
    """把素材拼成一条与旁白同长的视频。

    ``clip_boundaries`` 和 ``used_video_paths`` 一样是可选的出参：给一个空列表
    进来,这里会把每两段画面的交界时刻(相对成片开头的秒数)填进去。转场音效
    要知道"什么时候切的"才能响在点上,而这件事只有切片这一层知道——到了
    ``generate_video`` 手里就只剩一条拼好的 MP4 了。不给则一切照旧。

    ``clip_cut_sounds`` 与 ``clip_boundaries`` 一一对应,说的是每一刀该响哪
    一声：空字符串表示"跟整条片子一样","none" 表示这一刀不要响。每段自己挑
    的音效同样只有这一层知道是哪一段切到哪一段。

    ``edit_list`` 是时间线编辑用的可选入口：给定时按 ``[{path, start, end}]``
    原样渲染,跳过自动切片、去重排序、补时长和循环填充。不给时行为与以前
    完全一致——一键出片那条路不受本参数影响。

    ``edit_list`` renders exactly the clips given, in order, skipping the
    automatic slicing, unique-source prioritisation, duration fill and clip
    looping. Omitted, behaviour is unchanged.
    """
    # Direct callers and persisted tasks can still supply the raw string.
    # Normalize it once for all downstream enum access.
    video_concat_mode = VideoConcatMode(video_concat_mode or VideoConcatMode.random)
    audio_clip = AudioFileClip(audio_file)
    try:
        # 这里只需要读取旁白音频时长来决定素材视频拼接长度；后续不会再使用
        # audio_clip。读取完成后立即关闭，避免早退或异常路径泄漏文件句柄。
        audio_duration = audio_clip.duration
    finally:
        close_clip(audio_clip)
    logger.info(f"audio duration: {audio_duration} seconds")
    logger.info(f"maximum clip duration: {max_clip_duration} seconds")
    required_video_duration = _get_required_video_duration(audio_duration)
    logger.info(
        f"required video duration: {required_video_duration:.2f} seconds "
        f"(audio duration + {_VIDEO_DURATION_SAFETY_MARGIN:.2f}s safety margin)"
    )

    # 兼容 API 直接调用时未传转场模式的情况，避免后续访问 .value 时崩溃。
    transition_value = getattr(video_transition_mode, "value", video_transition_mode)
    normalized_clip_speed = utils.normalize_clip_speed(clip_speed)
    if normalized_clip_speed != 1.0:
        # 只记录一次最终生效值，既方便定位 API 越界参数被归一化的问题，
        # 也避免在逐片段热路径中重复输出相同日志。
        logger.info(f"clip playback speed: {normalized_clip_speed:.2f}x")
    # max_clip_duration 约束的是成片里的最终播放时长，而不是源视频读取时长。
    # MoviePy 以 0.5 倍速播放 1.5 秒源画面会得到 3 秒片段，以 2 倍速播放
    # 6 秒源画面同样会得到 3 秒片段。因此切片前必须按速度反推源时长；如果
    # 仍固定读取 3 秒再慢放、裁剪，下一段却从源视频第 3 秒开始，会跳过中间
    # 1.5 秒画面。该计算同时保证不同速度下的源时间线连续且无重叠。
    source_clip_duration = max_clip_duration * normalized_clip_speed
    output_dir = os.path.dirname(combined_video_path)

    aspect = VideoAspect(video_aspect)
    fit_mode = VideoFitMode(video_fit_mode)
    video_width, video_height = aspect.to_resolution()

    processed_clips = []
    subclipped_items = []
    video_duration = 0
    # 时间线给出的剪辑表是用户亲手拖的结果，必须原样渲染：不再按
    # max_clip_duration 切片、不去重排序、不补时长、不循环填充。
    render_edit_list = bool(edit_list)
    for video_path in [] if render_edit_list else video_paths:
        clip = None
        try:
            clip = _open_video_clip_quietly(video_path)
            clip_duration = float(clip.duration)
            clip_w, clip_h = clip.size
            if (
                not math.isfinite(clip_duration)
                or clip_duration <= 0
                or not all(
                    math.isfinite(float(dimension)) and float(dimension) > 0
                    for dimension in (clip_w, clip_h)
                )
            ):
                raise ValueError("invalid video duration or dimensions")
        except Exception as exc:
            logger.warning(
                f"skipping unreadable video source: path={video_path}, error={exc}"
            )
            continue
        finally:
            close_clip(clip)
        
        start_time = 0

        while start_time < clip_duration:
            end_time = min(start_time + source_clip_duration, clip_duration)

            # 保留所有有效分段。
            # 这样既不会丢掉“整段视频本身就短于 max_clip_duration”的素材，
            # 也不会吞掉长视频最后剩下的一小段尾部内容。
            if end_time > start_time:
                subclipped_items.append(
                    SubClippedVideoClip(
                        file_path=video_path,
                        start_time=start_time,
                        end_time=end_time,
                        width=clip_w,
                        height=clip_h,
                        source_file_path=video_path,
                    )
                )

            start_time = end_time
            if video_concat_mode.value == VideoConcatMode.sequential.value:
                break

    if render_edit_list:
        subclipped_items = _subclips_from_edit_list(edit_list)
        # 进度分母改用剪辑表总长：用户排的时间线可能比旁白长也可能比它短，
        # 继续拿旁白时长当分母会让进度条停在 60% 或者冲过 100%。
        required_video_duration = (
            sum(item.end_time - item.start_time for item in subclipped_items)
            / normalized_clip_speed
        )
        logger.info(
            f"rendering a timeline edit list of {len(subclipped_items)} clips, "
            f"total {required_video_duration:.2f}s"
        )
    else:
        subclipped_items = _prioritize_unique_source_clips(
            subclipped_items=subclipped_items,
            concat_mode=video_concat_mode,
            **({"source_usage": source_usage, "source_groups": source_groups}
               if source_usage is not None else {}),
        )
        
    logger.debug(f"total subclipped items: {len(subclipped_items)}")
    
    # Add downloaded clips over and over until the duration of the audio (max_duration) has been reached
    crossfade_value = VideoTransitionMode.cross_fade.value

    def transition_of(item):
        """这一段用哪种转场：自己挑过就用自己的，否则用整条片子的。"""
        own = getattr(item, "transition", None)
        if own:
            return None if own == "none" else own
        return transition_value

    # 下一段是叠化进来的那些段：它们要多带半秒尾巴，叠化时才有画面可叠。
    crossfades_out = {
        position
        for position in range(len(subclipped_items) - 1)
        if transition_of(subclipped_items[position + 1]) == crossfade_value
    }

    clip_cache_dir = os.path.join(output_dir or ".", _CLIP_CACHE_DIR)

    def process_one_clip(indexed_item):
        """把一个源片段裁剪、变速、转场后写出，失败时返回 None。"""
        index, subclipped_item = indexed_item
        source_clip = None
        clip = None
        clip_file = None
        # 这一段上次是不是已经处理过、而且什么都没变（见 _clip_cache_key）。
        own_transition = getattr(subclipped_item, "transition", None)
        planned_transition = transition_value
        if own_transition:
            planned_transition = None if own_transition == "none" else own_transition
        cache_key = ""
        if render_edit_list and planned_transition in (None, crossfade_value):
            cache_key = _clip_cache_key(
                subclipped_item.file_path,
                start=round(float(subclipped_item.start_time), 4),
                end=round(float(subclipped_item.end_time), 4),
                tail=index in crossfades_out,
                speed=normalized_clip_speed,
                canvas=[video_width, video_height],
                fit=fit_mode.value,
                transition=planned_transition,
                fps=fps,
                codec=_get_configured_video_codec(),
                camera=getattr(subclipped_item, "camera", None),
                # How a move is drawn can change: an older clip is not reused.
                camera_revision=camera_moves.REVISION
                if getattr(subclipped_item, "camera", None) else None,
            )
            kept = _cached_clip(clip_cache_dir, cache_key)
            if kept is not None:
                logger.debug(
                    f"clip {index + 1} is unchanged since the last render: reusing "
                    f"{os.path.basename(kept['path'])}"
                )
                reused = SubClippedVideoClip(
                    file_path=kept["path"],
                    duration=kept["duration"],
                    width=kept["width"],
                    height=kept["height"],
                    source_file_path=subclipped_item.source_file_path,
                    cut_sound=getattr(subclipped_item, "cut_sound", None),
                )
                reused.crossfade_in = planned_transition == crossfade_value
                return reused
        try:
            logger.debug(
                f"processing clip {index + 1}: {subclipped_item.width}x{subclipped_item.height}, "
                f"source: {os.path.basename(subclipped_item.source_file_path)}"
            )
            source_clip = _open_video_clip_quietly(subclipped_item.file_path)
            clip = source_clip.subclipped(
                subclipped_item.start_time, subclipped_item.end_time
            )
            # 要叠化到下一段：素材后面还有多的就多取半秒当尾巴。没有多的也
            # 不要紧，拼接那一步会把最后一帧定住补上。尾巴不算进这一段的时长。
            tail = 0.0
            if index in crossfades_out:
                spare = float(source_clip.duration) - float(subclipped_item.end_time)
                tail_source = min(
                    _CROSSFADE_SECONDS * normalized_clip_speed, max(0.0, spare)
                )
                if tail_source > 0.02:
                    clip = source_clip.subclipped(
                        subclipped_item.start_time,
                        subclipped_item.end_time + tail_source,
                    )
                    tail = tail_source / normalized_clip_speed
            # 播放速度属于素材本身属性，应在转场前应用。这样 Fade/Slide 等一秒转场
            # 不会跟随素材速度变成 0.5 秒或 2 秒；后续最大时长裁剪继续作为
            # 浮点误差或异常素材时长的安全兜底，保证最终片段不突破配置上限。
            if normalized_clip_speed != 1.0:
                clip = clip.with_speed_scaled(normalized_clip_speed)
            # Normalize every source clip before transitions are applied. In cover mode
            # the clip fills the canvas and the excess edges are cropped; contain keeps
            # the complete source frame and uses black bars for the unused area.
            clip_w, clip_h = clip.size
            if clip_w != video_width or clip_h != video_height:
                clip_ratio = clip.w / clip.h
                video_ratio = video_width / video_height
                logger.debug(
                    "resizing clip, "
                    f"source: {clip_w}x{clip_h}, ratio: {clip_ratio:.2f}, "
                    f"target: {video_width}x{video_height}, ratio: {video_ratio:.2f}, "
                    f"fit_mode: {fit_mode.value}"
                )
                clip = _fit_clip_to_canvas(
                    clip,
                    target_width=video_width,
                    target_height=video_height,
                    fit_mode=fit_mode,
                )

            # The camera move, on the frame as the video shows it. Before the
            # transition, which is laid over whatever the scene looks like.
            camera = getattr(subclipped_item, "camera", None)
            if camera:
                clip = camera_moves.applied(
                    clip, camera,
                    (float(subclipped_item.end_time) - float(subclipped_item.start_time))
                    / normalized_clip_speed)

            shuffle_side = random.choice(["left", "right", "top", "bottom"])
            # Short footage and faster playback can leave less than one second.
            # Keep the chosen transition inside the rendered clip's timeline.
            transition_duration = min(1.0, clip.duration)
            # 这一段自己挑过转场就用它的，没挑过才用整条片子的那一个。
            # "none" 是显式的"这一刀不要转场"，和"没挑过"不是一回事，所以它
            # 要能把整条片子的设置压下去。
            #
            # 必须是个新的局部变量：写回 transition_value 会把它变成本函数的
            # 局部名字,于是"没挑过"的那些段在读它时直接 UnboundLocalError；
            # 而且这个函数是并发跑的,改外层变量等于让各段互相串味。
            clip_transition = getattr(subclipped_item, "transition", None)
            effective_transition = transition_value
            if clip_transition:
                effective_transition = (
                    None if clip_transition == "none" else clip_transition
                )
            if effective_transition == VideoTransitionMode.fade_in.value:
                clip = video_effects.fadein_transition(clip, transition_duration)
            elif effective_transition == VideoTransitionMode.fade_out.value:
                clip = video_effects.fadeout_transition(clip, transition_duration)
            elif effective_transition == VideoTransitionMode.slide_in.value:
                clip = video_effects.slidein_transition(clip, transition_duration, shuffle_side)
            elif effective_transition == VideoTransitionMode.slide_out.value:
                clip = video_effects.slideout_transition(clip, transition_duration, shuffle_side)
            elif effective_transition == VideoTransitionMode.zoom_in.value:
                clip = video_effects.zoomin_transition(clip, 1)
            elif effective_transition == VideoTransitionMode.zoom_out.value:
                clip = video_effects.zoomout_transition(clip, 1)
            elif effective_transition == VideoTransitionMode.shuffle.value:
                transition_funcs = [
                    lambda c: video_effects.fadein_transition(c, transition_duration),
                    lambda c: video_effects.fadeout_transition(c, transition_duration),
                    lambda c: video_effects.slidein_transition(c, transition_duration, shuffle_side),
                    lambda c: video_effects.slideout_transition(c, transition_duration, shuffle_side),
                    lambda c: video_effects.zoomin_transition(c, 1),
                    lambda c: video_effects.zoomout_transition(c, 1),
                ]
                shuffle_transition = random.choice(transition_funcs)
                clip = shuffle_transition(clip)

            # 剪辑表里的出点就是用户拖到的位置，这里再按 max_clip_duration
            # 截一刀会把他拖长的片段悄悄切回 5 秒。
            if not render_edit_list and clip.duration - tail > max_clip_duration:
                clip = clip.subclipped(0, max_clip_duration + tail)

            # Write each candidate clip to a unique temporary file. Threads must not
            # share the same output path.
            # Distinct combinations can share a task/output directory. Reserve
            # an owned path so their encoders and cleanup never share a clip.
            with tempfile.NamedTemporaryFile(
                dir=output_dir or ".", prefix="temp-clip-", suffix=".mp4", delete=False
            ) as temporary_clip:
                clip_file = temporary_clip.name
            _write_videofile_with_codec_fallback(
                clip,
                clip_file,
                codec=_get_configured_video_codec(),
                logger=None,
                fps=fps,
            )

            clip_duration_saved = clip.duration - tail
            # 编码器已经写完、放手了：挪进缓存，下次什么都没变就直接用它。
            clip_file = _keep_clip(
                clip_cache_dir, cache_key, clip_file, clip_duration_saved, clip_w, clip_h
            )
            processed_clip = SubClippedVideoClip(
                file_path=clip_file,
                duration=clip_duration_saved,
                width=clip_w,
                height=clip_h,
                source_file_path=subclipped_item.source_file_path,
                # 交界时刻是从处理完的片段上数出来的，所以这一声要跟着传下去。
                cut_sound=getattr(subclipped_item, "cut_sound", None),
            )
            # 切到这一段时是不是叠化。拼接那一步据此决定这一刀怎么接。
            processed_clip.crossfade_in = effective_transition == crossfade_value
            clip_file = None
            return processed_clip
        except Exception as exc:
            logger.error(f"failed to process clip: {str(exc)}")
            return None
        finally:
            # The derived clip shares its FFmpeg reader with the source. If
            # subclipping itself failed, close the original source instead.
            close_clip(clip if clip is not None else source_clip)
            # MoviePy may leave a truncated MP4 even when encoding raises. It
            # was never returned, so concat cleanup cannot see it.
            # Close the reader first so Windows can remove the partial file.
            if clip_file:
                delete_files(clip_file)

    # 片段始终在线程池里处理。逐片段日志是这一阶段唯一的进度信息，绑定到
    # 发起合成的线程后，WebUI 的任务日志才能收集到它们。
    process_clip_in_task_scope = logging_utils.bind_log_scope(process_one_clip)
    clip_processing_workers = 1
    if len(subclipped_items) >= 2:
        clip_processing_workers = min(_get_clip_processing_concurrency(), len(subclipped_items))
    with ThreadPoolExecutor(
        max_workers=clip_processing_workers,
        thread_name_prefix="clip-process",
    ) as executor:
        next_candidate_index = 0
        while next_candidate_index < len(subclipped_items) and (
            render_edit_list or video_duration < required_video_duration
        ):
            remaining_duration = required_video_duration - video_duration
            batch = []
            batch_duration = 0.0
            candidate_index = next_candidate_index
            # 剪辑表要全部渲染，但仍然分批提交：一次性把几十段 4K 素材塞进
            # 线程池会把内存顶爆，分批的意义在这里和自动模式一样。
            batch_limit = max(1, _get_clip_processing_concurrency()) if render_edit_list else 0
            while candidate_index < len(subclipped_items) and (
                len(batch) < batch_limit
                if render_edit_list
                else batch_duration < remaining_duration
            ):
                subclipped_item = subclipped_items[candidate_index]
                source_duration = subclipped_item.end_time - subclipped_item.start_time
                output_duration = min(
                    max_clip_duration,
                    source_duration / normalized_clip_speed,
                )
                batch.append((candidate_index, subclipped_item))
                batch_duration += output_duration
                candidate_index += 1
            if not batch:
                break
            for processed_clip in executor.map(process_clip_in_task_scope, batch):
                if processed_clip is None:
                    continue
                processed_clips.append(processed_clip)
                video_duration += processed_clip.duration
                # 每段 4K 素材要处理十几秒，逐段报告覆盖时长，日志和进度条
                # 才能反映这一阶段仍在推进。
                logger.info(
                    f"processed clip {len(processed_clips)}: "
                    f"{video_duration:.1f} of {required_video_duration:.1f}s covered"
                )
                _report_clip_progress(
                    progress_callback, video_duration, required_video_duration
                )
            next_candidate_index = candidate_index
    
    # loop processed clips until the video duration covers the audio duration and the small safety margin.
    if render_edit_list and video_duration + 0.05 < audio_duration:
        # 时间线比旁白短是用户的选择，不替他循环补片；但旁白会被
        # concat 之后的音频阶段按成片长度截断，这件事必须说出来。
        logger.warning(
            f"the timeline is {video_duration:.2f}s but the narration is "
            f"{audio_duration:.2f}s; the narration will be cut off at the end "
            "of the last clip"
        )
    if not render_edit_list and video_duration < required_video_duration:
        logger.warning(
            f"video duration ({video_duration:.2f}s) is shorter than required duration "
            f"({required_video_duration:.2f}s), looping clips to match audio length."
        )
        base_clips = processed_clips.copy()
        for clip in itertools.cycle(base_clips):
            if video_duration >= required_video_duration:
                break
            processed_clips.append(clip)
            video_duration += clip.duration
        logger.info(
            f"video duration: {video_duration:.2f}s, audio duration: {audio_duration:.2f}s, "
            f"required duration: {required_video_duration:.2f}s, "
            f"looped {len(processed_clips)-len(base_clips)} clips"
        )
     
    # merge video clips progressively, avoid loading all videos at once to avoid memory overflow
    logger.info("starting clip merging process")
    if not processed_clips:
        if video_paths:
            raise RuntimeError("no readable video clips available for merging")
        logger.warning("no clips available for merging")
        return combined_video_path
    
    clip_files = [clip.file_path for clip in processed_clips]
    logger.info(f"concatenating {len(clip_files)} clips with ffmpeg")
    # 有任何一刀是叠化，就走会叠的那条拼接；一刀都没有时和以前完全一样。
    fades = [
        crossfade_seconds(clip.duration, following.duration)
        if getattr(following, "crossfade_in", False) else 0.0
        for clip, following in zip(processed_clips, processed_clips[1:])
    ] + [0.0]
    try:
        if any(fades):
            logger.info(f"{sum(1 for fade in fades if fade)} of the cuts are crossfades")
            crossfade_video_clips_with_ffmpeg(
                pieces=[
                    (clip.file_path, clip.duration, fade)
                    for clip, fade in zip(processed_clips, fades)
                ],
                output_file=combined_video_path,
                threads=threads,
                output_dir=output_dir,
                max_duration=None if render_edit_list else audio_duration,
            )
        else:
            concat_video_clips_with_ffmpeg(
                clip_files=clip_files,
                output_file=combined_video_path,
                threads=threads,
                output_dir=output_dir,
                # 自动模式下成片按旁白长度收尾(多出来的安全余量会被截掉)；
                # 时间线模式下长度由用户决定，这里不能再按旁白截。
                max_duration=None if render_edit_list else audio_duration,
            )
        if used_video_paths is not None or clip_boundaries is not None:
            # Exclude safety-margin clips that FFmpeg trims entirely from the output.
            elapsed = 0.0
            # 时间线模式不按旁白截断，所以每一段都真的进了成片。
            usable_duration = video_duration if render_edit_list else audio_duration
            for position, clip in enumerate(processed_clips):
                if elapsed >= usable_duration:
                    break
                if used_video_paths is not None:
                    used_video_paths.append(clip.source_file_path)
                elapsed += clip.duration
                # 交界时刻就是上一段结束、下一段开始的那一瞬。最后一段结束时
                # 没有下一段，成片也到头了，那里不该再响一声。
                if clip_boundaries is not None and 0.0 < elapsed < usable_duration:
                    clip_boundaries.append(elapsed)
                    # 这一刀响什么，由**切过去的那一段**说了算：用户在界面上
                    # 挑的是"这一段怎么出场"。所以取下一段的选择，不是这一段的。
                    if clip_cut_sounds is not None:
                        following = processed_clips[position + 1:position + 2]
                        clip_cut_sounds.append(
                            (
                                getattr(following[0], "cut_sound", None)
                                if following
                                else None
                            )
                            or ""
                        )
    finally:
        # FFmpeg failures and timeouts must not strand one encoded MP4 per clip.
        # Repeated clips share a path; delete_files already deduplicates them.
        # 留给下次出片的那些不删（见 _clip_cache_key）。
        delete_files([path for path in clip_files if not _in_clip_cache(path)])
            
    if render_edit_list:
        # 拼成了才清：这一次没用到的旧片段不再属于这条时间线。
        _prune_clip_cache(clip_cache_dir, clip_files)
    logger.info("video combining completed")
    return combined_video_path


def wrap_text(text, max_width, font="Arial", fontsize=60, *, shaped=None, fallbacks=None):
    # 字幕换行必须在真正创建 TextClip 前完成，否则 MoviePy 只会按原始文本
    # 计算渲染区域。这里用 PIL 按当前字体和字号测量宽度，确保每一行都尽量
    # 控制在视频可用宽度内，避免大字号或中文长句直接溢出画面。
    # 含阿拉伯字母的字幕整段由 khatt 整形绘制（见 subtitle_shaping），手工
    # 换行拆出的每一行（包括其中的英文翻译行）都要按 khatt 测量。
    if shaped is None:
        shaped = subtitle_shaping.needs_shaping(text)
    if "\n" in text:
        # Hard breaks in SRT text are separate layout lines. Measuring a token
        # across a newline makes Pillow count both lines as one wide string,
        # then character wrapping can split an otherwise fitting word.
        wrapped_lines = [
            wrap_text(
                line, max_width, font=font, fontsize=fontsize, shaped=shaped, fallbacks=fallbacks
            )
            for line in text.split("\n")
        ]
        return "\n".join(line for line, _ in wrapped_lines), sum(
            height for _, height in wrapped_lines
        )

    # 阿拉伯字母文本必须按整形后的字形、并用实际绘制时的字体（缺字时的
    # 后备字体）测量，换行和高度才与最终字幕一致；Pillow 未整形时测得的是
    # 断开的独立字形宽度。手工换行的每一行本就是独立段落（如阿拉伯语下面
    # 跟一行英文翻译），自动折出的行则带上原段落的方向标记，测量时也带上
    # 它，使测量与渲染方向一致。后备字体画不出的字符（如夹杂的中文）由所选
    # 字体绘制，测量时同样计入（见 subtitle_shaping.fallback_fonts）。
    direction_mark = ""
    if shaped:
        selected_font = font
        font, _ = subtitle_shaping.resolve_font(font, text)
        if fallbacks is None:
            fallbacks = subtitle_shaping.fallback_fonts(font, selected_font)
        if text.strip():
            direction_mark = subtitle_shaping.direction_mark(text)
    shaped_font_path = font
    font = ImageFont.truetype(font, fontsize)
    max_width = int(max_width)

    # getbbox() 返回的是“当前字形的可见墨迹高度”，并不是字体行高。例如只含
    # A、m、n 等无下伸部字符的英文会缺少 descent，多行时这个误差会逐行累积，
    # 最终让 TextClip 的最后一行被画布裁掉。ascent + descent 来自字体自身，
    # 不受具体语种和字符组合影响，也与 MoviePy 的 baseline 绘制模型一致。
    ascent, descent = font.getmetrics()
    line_height = int(ascent + descent)
    if line_height <= 0:
        # 正常 TrueType/OpenType 字体不会进入这里；保留可诊断日志和字号兜底，
        # 避免损坏或非常规字体返回异常 metrics 后生成零高度字幕。
        logger.warning(
            "invalid subtitle font metrics, fallback to font size: "
            f"ascent={ascent}, descent={descent}, fontsize={fontsize}"
        )
        line_height = max(1, int(fontsize))

    def get_text_size(inner_text):
        inner_text = inner_text.strip()
        if not inner_text:
            return 0, line_height
        if shaped:
            width = subtitle_shaping.text_width(
                direction_mark + inner_text, shaped_font_path, fontsize, fallbacks
            )
            return width, line_height
        left, top, right, bottom = font.getbbox(inner_text)
        # bbox 仍适合测量换行所需的实际宽度；高度必须始终使用稳定字体行高。
        return right - left, line_height

    width, height = get_text_size(text)
    if width <= max_width:
        # SRT 条目允许作者手工换行。即使整段文本在宽度上不需要再次折行，
        # 画布高度仍必须按现有行数计算，否则第二行及后续行会被裁掉。
        return direction_mark + text, (text.count("\n") + 1) * line_height

    def attached_text_units(token):
        units = []
        for char in token:
            if units and unicodedata.category(char).startswith("M"):
                units[-1] += char
            else:
                units.append(char)
        return units

    def split_long_token(token):
        # 当一个 token 本身就超宽时（常见于中文无空格长句，或英文超长单词），
        # 退化为字符级拆分。关键点是：检测到 candidate 超宽时，先提交上一个
        # 仍然合法的 current，再把当前字符放入下一行，不能把超宽字符塞回上一行。
        lines = []
        current = ""
        for char in attached_text_units(token):
            candidate = f"{current}{char}"
            candidate_width, _ = get_text_size(candidate)
            if candidate_width <= max_width or not current:
                current = candidate
                continue
            lines.append(current)
            current = char
        if current:
            lines.append(current)
        return lines

    lines = []
    current = ""
    words = text.split(" ")
    for word in words:
        candidate = f"{current} {word}".strip() if current else word
        candidate_width, _ = get_text_size(candidate)
        if candidate_width <= max_width:
            current = candidate
            continue

        if current:
            lines.append(current)

        word_width, _ = get_text_size(word)
        if word_width <= max_width:
            current = word
        else:
            # 最后一段仍未占满整行，后续单词应继续尝试接在它后面，
            # 否则每个超长词之后都会多出一行。
            pieces = split_long_token(word)
            lines.extend(pieces[:-1])
            current = pieces[-1] if pieces else ""

    if current:
        lines.append(current)

    line_start_punctuation = "，。！？；：、,.!?;:)]}）】》」』”’"
    # 阿拉伯字母单词不能拆开（会破坏字母连写），不做下面的标点调整。
    for index in range(1, 1 if shaped else len(lines)):
        # 中文长句按字符拆分时，最后一个句号、逗号等闭合标点可能被单独
        # 放到下一行，导致字幕背景被异常撑高，视觉上像一个小点掉在正文
        # 下方。这里在不重新设计换行算法的前提下，把上一行最后一个字
        # 移到标点行前面，让标点跟随文字显示，兼容中英文常见闭合标点。
        if not lines[index] or lines[index][0] not in line_start_punctuation:
            continue
        if len(lines[index - 1]) <= 1:
            continue

        previous_units = attached_text_units(lines[index - 1])
        if len(previous_units) <= 1:
            continue
        last_unit = previous_units[-1]
        candidate = f"{last_unit}{lines[index]}"
        candidate_width, _ = get_text_size(candidate)
        if candidate_width <= max_width:
            lines[index] = candidate
            lines[index - 1] = lines[index - 1][:-len(last_unit)]

    result = "\n".join(
        direction_mark + line.strip() for line in lines if line.strip()
    ).strip()
    # 高度以最终结果为准。原文本中的显式换行可能保留在某个 token 内，
    # 此时临时 lines 列表的长度不等于 MoviePy 实际渲染的行数。
    height = (result.count("\n") + 1) * line_height
    return result, height


def _hex_to_rgb(color: str) -> tuple[int, int, int]:
    # Match the Pillow color syntax accepted by subtitle preflight.
    # The background clip sets opacity separately from the color value.
    if isinstance(color, str):
        try:
            return ImageColor.getcolor(color, "RGB")
        except (ValueError, TypeError):
            pass
    return (0, 0, 0)


def _rounded_subtitle_background_clip(
    width: int,
    height: int,
    color: str,
    alpha: int = 140,
    radius: int = 16,
) -> ImageClip:
    # 新字幕背景仅在用户显式开启时使用：通过 RGBA 图片绘制圆角半透明底板，
    # 再交给 MoviePy 作为透明 ImageClip 参与合成。这样默认路径完全不变，
    # 同时可以低成本试验更柔和的字幕视觉效果。
    rgb = _hex_to_rgb(color)
    safe_alpha = max(0, min(255, int(alpha)))
    img = Image.new("RGBA", (width, height), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)
    draw.rounded_rectangle(
        [0, 0, max(0, width - 1), max(0, height - 1)],
        radius=max(0, int(radius)),
        fill=(rgb[0], rgb[1], rgb[2], safe_alpha),
    )
    return ImageClip(np.array(img), transparent=True)


def _get_visible_center_position(
    text_clip: TextClip,
    container_width: int,
    container_height: int,
) -> tuple[int, int]:
    """
    按文字真实可见像素把 TextClip 放到背景容器中心。

    MoviePy 的 TextClip 会按字体行高和 baseline 创建透明画布。很多字体的
    可见字形并不在这个画布的几何中心，直接 `with_position("center")`
    会把整块透明画布居中，导致字幕看起来偏上或偏下。这里读取 TextClip
    的透明 mask，只根据实际有像素的 bbox 计算偏移，让用户看到的文字
    在字幕背景里视觉居中。
    """
    x = int(round((container_width - text_clip.w) / 2))
    y = int(round((container_height - text_clip.h) / 2))

    try:
        if text_clip.mask is None:
            return x, y

        mask_frame = text_clip.mask.get_frame(0)
        ys, _ = np.where(mask_frame > 0.01)
        if len(ys) == 0:
            return x, y

        visible_top = int(ys.min())
        visible_bottom = int(ys.max())
        visible_height = visible_bottom - visible_top + 1
        y = int(round((container_height - visible_height) / 2 - visible_top))
    except Exception as exc:
        logger.debug(f"failed to center subtitle text by visible mask: {str(exc)}")

    return x, y


def validate_subtitle_colors(params: VideoParams) -> None:
    """Reject colors Pillow cannot render, before generation services run."""
    if not params.subtitle_enabled:
        return
    colors = [("text_fore_color", params.text_fore_color)]
    # Rendering truncates the width to an integer; a zero-width stroke is unused.
    if int(params.stroke_width) > 0:
        colors.append(("stroke_color", params.stroke_color))
    if isinstance(params.text_background_color, str):
        colors.append(("text_background_color", params.text_background_color))
    for field, value in colors:
        if value is None:
            continue
        try:
            ImageColor.getcolor(value, "RGBA")
        except (ValueError, TypeError) as exc:
            raise ValueError(f"invalid subtitle color: {field}") from exc


def subtitle_colors_are_indistinguishable(params: VideoParams) -> bool:
    """判断字幕文字和背景是否同色，提醒用户可能无法看清字幕。"""
    if not params.subtitle_enabled or not params.text_background_color:
        return False

    def normalize_color(value):
        if isinstance(value, bool):
            return "#000000" if value else ""
        return str(value or "").strip().lower()

    text_color = normalize_color(params.text_fore_color)
    background_color = normalize_color(params.text_background_color)
    return bool(text_color and text_color == background_color)


@lru_cache(maxsize=64)
def _subtitle_font_supports_sample(font_path: str, sample: str) -> bool:
    """检查字体是否包含样本文字需要的字形，并缓存重复检查结果。"""
    try:
        font = ImageFont.truetype(font_path, 30)
        missing_mask = font.getmask("\U0010ffff")
        missing_signature = (
            missing_mask.size,
            missing_mask.getbbox(),
            bytes(missing_mask),
        )
        for char in sample:
            char_mask = font.getmask(char)
            char_signature = (
                char_mask.size,
                char_mask.getbbox(),
                bytes(char_mask),
            )
            if char_mask.getbbox() is None or char_signature == missing_signature:
                return False
        return True
    except Exception as e:
        # 字体探测失败不应阻止用户生成；保留日志供环境兼容问题排查。
        logger.warning(f"failed to inspect subtitle font glyphs: {font_path}, {e}")
        return True


def subtitle_font_supports_text(font_path: str, text: str) -> bool:
    """检查字体能否绘制文本中的字母和数字，忽略空白及标点符号。"""
    sample = "".join(
        dict.fromkeys(
            char
            for char in str(text or "")
            if unicodedata.category(char)[0] in {"L", "N"}
        )
    )[:64]
    if not sample:
        return True
    if subtitle_shaping.needs_shaping(sample):
        # 阿拉伯字母文本由 khatt 绘制，所选字体缺字时改用后备字体：
        # 判断实际用来绘制的字体能否画出全部字母和数字。
        return subtitle_shaping.supports_text(font_path, sample)
    return _subtitle_font_supports_sample(font_path, sample)


def _load_transition_sound_samples(sound_file: str) -> tuple[np.ndarray, int]:
    """把一段转场音效整个读进内存，裁到播放上限并补上淡出。

    不能把同一个 ``AudioFileClip`` 挂到十几个剪辑点上：它们共用一个 FFmpeg
    reader，合成时读取指针被来回拉扯，漏播和串音都会出现。音效本来就只有一两
    秒，一次解码成数组之后每个剪辑点各用各的一份，互不干扰。

    素材站的"转场音效"里混着几十秒的环境音，整段铺在剪辑点上会盖掉旁白，
    所以超长的只取开头那一截，末尾线性淡出——硬切会"啪"一声。
    """
    source_clip = AudioFileClip(sound_file)
    try:
        fps = int(getattr(source_clip, "fps", 0) or 44100)
        playable = min(
            float(source_clip.duration or 0.0),
            transition_sound_service.MAX_TRANSITION_SOUND_SECONDS,
        )
        sample_count = int(playable * fps)
        if sample_count <= 1:
            raise ValueError(f"transition sound has no audio: {sound_file}")
        # 分块读，而且块要小。MoviePy 2.1.2 的音频 reader 在一次请求跨过
        # ``buffersize // 2`` 个采样时会走一条坏掉的递归分支（readers.py:229
        # 把布尔掩码当成时间点传回自己），于是抛出 "Accessing time t=1.00-1.00"
        # 这种看起来像越界、其实跟越界无关的 OSError。而短文件的 buffersize
        # 就是文件自己的长度，所以一个 1.5 秒的 whoosh 整段读必然踩中。
        # 块大小按采样数自适应：永远不超过文件的四分之一，就一定在半个
        # buffersize 以内。
        chunk_size = max(1, min(1024, sample_count // 4))
        samples = np.concatenate(
            [
                source_clip.get_frame(
                    np.arange(begin, min(begin + chunk_size, sample_count)) / fps
                )
                for begin in range(0, sample_count, chunk_size)
            ]
        )
    finally:
        close_clip(source_clip)

    samples = np.array(samples, dtype=float)
    if samples.ndim == 1:
        # 单声道文件解码出来是一维的；AudioArrayClip 要的是 (采样数, 声道数)。
        samples = samples[:, None]

    fade_samples = min(
        len(samples),
        int(transition_sound_service.TRANSITION_SOUND_FADE_SECONDS * fps),
    )
    if fade_samples > 1:
        envelope = np.linspace(1.0, 0.0, fade_samples)
        samples[-fade_samples:] *= envelope[:, None]
    return samples, fps


def _resolve_cut_sounds(
    times: List[float],
    names: List[str] | None,
    default_name: str,
) -> dict[str, List[float]]:
    """把"每一刀响哪一声"整理成 ``{音效文件: [时刻...]}``。

    按文件分组而不是逐刀解析：同一个音效在一条片子里会用上十几次，而解析
    一次要读盘、重采样。分组之后每个文件只解析一次。

    名字解析不出来（换了台机器、音效被删了）时跳过那一刀并写日志，而不是让
    整次渲染失败：渲染已经走到最后一步，为一声 whoosh 丢掉整条片子不值得，
    但必须把名字写进日志，否则用户只会觉得"选了却没响"。
    """
    grouped: dict[str, List[float]] = {}
    for position, start in enumerate(times):
        chosen = ""
        if names is not None and position < len(names):
            chosen = str(names[position] or "").strip()
        if chosen == "none":
            # 这一刀被显式关掉了。
            continue
        name = chosen or default_name
        if not name or name == "none":
            continue
        try:
            resolved = transition_sound_service.resolve_transition_sound(str(name))
        except ValueError as exc:
            logger.error(
                f"skipping the transition sound at {float(start):.2f}s because "
                f"it cannot be resolved: name={name}, error={str(exc)}"
            )
            continue
        grouped.setdefault(resolved, []).append(float(start))
    return grouped


def _build_transition_sound_clips(
    sound_file: str,
    times: List[float],
    volume: float,
    timeline_duration: float,
) -> List[AudioArrayClip]:
    """在每个剪辑点上放一份音效，并保证它不会伸到成片结尾之外。

    超出成片长度的音频会把 ``CompositeAudioClip`` 的时长一起拉长，写出来的
    视频末尾就会多出一截黑屏配声音。所以最后一个剪辑点附近的音效按剩余时间
    截断，截不下一点点的就干脆不放。
    """
    samples, fps = _load_transition_sound_samples(sound_file)
    samples = samples * float(volume)
    sound_duration = len(samples) / fps

    sound_clips: List[AudioArrayClip] = []
    for raw_start in times:
        start = float(raw_start)
        if start <= 0 or start >= timeline_duration:
            continue
        playable_samples = samples
        remaining = timeline_duration - start
        if remaining < sound_duration:
            keep = int(remaining * fps)
            if keep <= 1:
                continue
            playable_samples = samples[:keep]
        sound_clips.append(AudioArrayClip(playable_samples, fps=fps).with_start(start))
    return sound_clips


def generate_video(
    video_path: str,
    audio_path: str,
    subtitle_path: str,
    output_file: str,
    params: VideoParams,
    bgm_file_override: str | None = None,
    transition_sound_times: List[float] | None = None,
    transition_sound_names: List[str] | None = None,
) -> bool:
    """
    合成最终视频，并返回本次背景音乐处理是否成功。

    返回值只描述 BGM 处理状态：没有请求 BGM 或成功混合时返回 True；请求了
    BGM 但加载、特效或混合失败时返回 False。即使 BGM 失败仍会继续输出只有
    旁白的视频，让任务编排层决定是否向用户展示降级警告。
    """
    aspect = VideoAspect(params.video_aspect)
    video_width, video_height = aspect.to_resolution()

    logger.info(f"generating video: {video_width} x {video_height}")
    logger.info(f"  ① video: {video_path}")
    logger.info(f"  ② audio: {audio_path}")
    logger.info(f"  ③ subtitle: {subtitle_path}")
    logger.info(f"  ④ output: {output_file}")

    # https://github.com/harry0703/MoneyPrinterTurbo/issues/217
    # PermissionError: [WinError 32] The process cannot access the file because it is being used by another process: 'final-1.mp4.tempTEMP_MPY_wvf_snd.mp3'
    # write into the same directory as the output file
    output_dir = os.path.dirname(output_file)

    font_path = ""
    if params.subtitle_enabled:
        if not params.font_name:
            params.font_name = "STHeitiMedium.ttc"
        # API 入口虽已预检，WebUI、CLI 和内部调用仍可直接进入渲染层；
        # 始终以真实路径校验字体必须留在 resource/fonts，阻断绝对路径、
        # ../ 穿越及指向目录外的符号链接，再交给 PIL/MoviePy 打开。
        font_path = file_security.resolve_path_within_directory(
            utils.font_dir(), params.font_name
        )
        if os.name == "nt":
            font_path = font_path.replace("\\", "/")

        logger.info(f"  ⑤ font: {font_path}")

    def resolve_subtitle_background_color():
        # 兼容历史参数：API 里 `text_background_color` 既可能是布尔值，
        # 也可能是实际颜色字符串。统一在这里归一化，避免把 True/False
        # 直接传给 TextClip 后出现不可预期的渲染结果。
        if isinstance(params.text_background_color, bool):
            return "#000000" if params.text_background_color else None
        return params.text_background_color

    # 阿拉伯字母字幕使用的字体按整条视频的全部字幕一次确定（见字幕加载处），
    # 避免同一视频中逐条字幕在两种字体之间来回切换。
    shaped_font = font_path

    def subtitle_text_max_width(font_size):
        """字幕换行可用的宽度。切条和画字读的是同一个数，不然量的和画的不是
        一回事：量出来两行、画出来三行，就还是一屏的字。"""
        bg_color = resolve_subtitle_background_color()
        rounded = bool(
            getattr(params, "rounded_subtitle_background", False) and bg_color
        )
        padding_ratio = 0.4 if rounded else 0.6
        pad_x = int(font_size * padding_ratio) if bg_color else 0
        return max(1, int(video_width * 0.9) - 2 * pad_x)

    def count_subtitle_lines(text):
        """这段字画上去会占几行。按真正会用的字体字号去量。"""
        shaped = subtitle_shaping.needs_shaping(text)
        clip_font = shaped_font if shaped else font_path
        clip_fallbacks = (
            subtitle_shaping.fallback_fonts(shaped_font, font_path) if shaped else []
        )
        font_size = int(params.font_size)
        wrapped, _ = wrap_text(
            text,
            max_width=subtitle_text_max_width(font_size),
            font=clip_font,
            fontsize=font_size,
            fallbacks=clip_fallbacks,
        )
        return wrapped.count("\n") + 1

    def create_text_clip(subtitle_item):
        params.font_size = int(params.font_size)
        params.stroke_width = int(params.stroke_width)
        phrase = subtitle_item[1]
        shaped = subtitle_shaping.needs_shaping(phrase)
        clip_font = shaped_font if shaped else font_path
        clip_fallbacks = subtitle_shaping.fallback_fonts(shaped_font, font_path) if shaped else []
        max_width = video_width * 0.9
        bg_color = resolve_subtitle_background_color()
        rounded_bg_enabled = bool(
            getattr(params, "rounded_subtitle_background", False) and bg_color
        )
        has_subtitle_background = bool(bg_color)
        # 圆角背景按文字真实宽度生成，左右留白应更克制；旧矩形背景仍保留
        # 较大的安全边距，避免历史配置中的长字幕贴边或被裁切。
        padding_ratio = 0.4 if rounded_bg_enabled else 0.6
        pad_x = int(params.font_size * padding_ratio) if has_subtitle_background else 0
        # 字幕背景需要给文字左右留出明确内边距。先从可用宽度中扣除
        # padding 再换行，避免长英文或大字号刚好撑满 90% 视频宽度后，
        # 文字贴到背景框边缘，看起来像被裁切。普通矩形背景和圆角背景
        # 都走这条逻辑；无背景字幕则保持原有最大宽度。
        text_max_width = subtitle_text_max_width(params.font_size)
        wrapped_txt, txt_height = wrap_text(
            phrase,
            max_width=text_max_width,
            font=clip_font,
            fontsize=params.font_size,
            fallbacks=clip_fallbacks,
        )
        interline = int(params.font_size * 0.25)
        line_count = wrapped_txt.count("\n") + 1
        vertical_padding = int(params.font_size * 0.35)
        # Pillow/MoviePy 会把描边向字形上下两侧扩张，并把这部分计入每一行
        # 的行进高度。若只在整个字幕块外增加一次描边留白，粗描边多行文本
        # 仍会逐行累积误差。这里按实际行数计入双侧描边空间，默认细描边只
        # 增加少量高度，而“小字号 + 粗描边 + 多行”也能完整显示。
        stroke_padding = int(params.stroke_width * 2 * line_count)
        text_clip_margin_y = max(
            int(params.font_size * 0.3), int(params.stroke_width * 2)
        )
        # MoviePy 在 `method=label` 下会自动收缩文本框高度，遇到多行字幕、
        # 描边或背景色时，容易把最后一行的下半部分裁掉。这里显式传入
        # 一个更保守的高度，把行间距和额外上下留白一并算进去，保证字幕
        # 背景框与文字本身都能完整渲染出来。
        clip_h = int(
            txt_height
            + vertical_padding
            + (interline * line_count)
            + stroke_padding
        )

        if rounded_bg_enabled:
            # 圆角背景需要贴合文字宽度，而不是沿用 90% 视频宽度。这里先用
            # PIL 测量最长一行文字，再加水平内边距，避免短字幕出现过宽底板。
            try:
                if shaped:
                    # 阿拉伯字母文本按整形后的字形和实际绘制字体测量。
                    text_w = max(
                        subtitle_shaping.text_width(
                            line, clip_font, params.font_size, clip_fallbacks
                        )
                        for line in wrapped_txt.split("\n")
                    )
                else:
                    font = ImageFont.truetype(font_path, params.font_size)
                    text_w = max(
                        int(font.getbbox(line)[2] - font.getbbox(line)[0])
                        for line in wrapped_txt.split("\n")
                    )
            except Exception as exc:
                logger.warning(
                    f"failed to measure subtitle text width, fallback to max width: {str(exc)}"
                )
                text_w = int(max_width)

            box_w = max(1, min(int(max_width), text_w + 2 * pad_x))
            radius = max(8, int(params.font_size * 0.4))
            text_clip = subtitle_shaping.text_clip(
                TextClip,
                shaped_font=shaped_font,
                text=wrapped_txt,
                font=font_path,
                font_size=params.font_size,
                color=params.text_fore_color,
                bg_color=None,
                stroke_color=params.stroke_color,
                stroke_width=params.stroke_width,
                interline=interline,
                size=(box_w, None),
                text_align="center",
                margin=(0, text_clip_margin_y),
            )
            clip_h = max(clip_h, text_clip.h)
            bg_clip = _rounded_subtitle_background_clip(
                width=box_w,
                height=clip_h,
                color=bg_color,
                alpha=140,
                radius=radius,
            )
            text_position = _get_visible_center_position(text_clip, box_w, clip_h)
            _clip = CompositeVideoClip(
                [bg_clip, text_clip.with_position(text_position)],
                size=(box_w, clip_h),
            )
        elif bg_color:
            size = (
                int(max_width),
                clip_h,
            )
            text_clip = subtitle_shaping.text_clip(
                TextClip,
                shaped_font=shaped_font,
                text=wrapped_txt,
                font=font_path,
                font_size=params.font_size,
                color=params.text_fore_color,
                bg_color=None,
                stroke_color=params.stroke_color,
                stroke_width=params.stroke_width,
                interline=interline,
                size=(int(max_width), None),
                text_align="center",
                margin=(0, text_clip_margin_y),
            )
            size = (size[0], max(size[1], text_clip.h))
            bg_clip = _rounded_subtitle_background_clip(
                width=size[0],
                height=size[1],
                color=bg_color,
                alpha=255,
                radius=0,
            )
            text_position = _get_visible_center_position(text_clip, size[0], size[1])
            _clip = CompositeVideoClip(
                [bg_clip, text_clip.with_position(text_position)],
                size=size,
            )
        else:
            size = (
                int(max_width),
                clip_h,
            )
            if shaped:
                # khatt 让画布容纳全部墨迹（例如高出字体上沿的古兰经停顿符号），
                # 按上面的公式固定高度可能把它们裁掉，所以先量出自然高度。
                with subtitle_shaping.text_clip(
                    TextClip,
                    shaped_font=shaped_font,
                    text=wrapped_txt,
                    font=font_path,
                    font_size=params.font_size,
                    stroke_width=params.stroke_width,
                    interline=interline,
                    size=(size[0], None),
                    text_align="center",
                ) as natural:
                    size = (size[0], max(size[1], natural.h))
            _clip = subtitle_shaping.text_clip(
                TextClip,
                shaped_font=shaped_font,
                text=wrapped_txt,
                font=font_path,
                font_size=params.font_size,
                color=params.text_fore_color,
                bg_color=None,
                stroke_color=params.stroke_color,
                stroke_width=params.stroke_width,
                interline=interline,
                size=size,
                text_align="center",
            )
        duration = subtitle_item[0][1] - subtitle_item[0][0]
        _clip = _clip.with_start(subtitle_item[0][0])
        _clip = _clip.with_end(subtitle_item[0][1])
        _clip = _clip.with_duration(duration)

        # 弹跳动画只在用户显式选择时启用；默认 none 完全沿用原字幕渲染路径。
        anim_type = getattr(params, "subtitle_animation", "none")
        if anim_type in ("pop_spring", "spring", "pop"):
            _clip = _apply_subtitle_spring_animation(_clip, duration)

        if params.subtitle_position == "bottom":
            _clip = _clip.with_position(("center", video_height * 0.95 - _clip.h))
        elif params.subtitle_position == "top":
            _clip = _clip.with_position(("center", video_height * 0.05))
        elif params.subtitle_position in ("two_thirds_bottom", "two_thirds", "2/3_bottom"):
            # 2/3 from the bottom = 1/3 from the top: y = (video_height - _clip.h) * (1/3)
            y_two_thirds = (video_height - _clip.h) / 3.0
            _clip = _clip.with_position(("center", y_two_thirds))
        elif params.subtitle_position == "custom":
            # Ensure the subtitle is fully within the screen bounds
            margin = 10  # Additional margin, in pixels
            max_y = video_height - _clip.h - margin
            min_y = margin
            custom_y = (video_height - _clip.h) * (params.custom_position / 100)
            custom_y = max(
                min_y, min(custom_y, max_y)
            )  # Constrain the y value within the valid range
            _clip = _clip.with_position(("center", custom_y))
        else:  # center
            _clip = _clip.with_position(("center", "center"))
        return _clip

    # MoviePy 的 CompositeAudioClip.close() 不会关闭子 AudioFileClip。这里用
    # ExitStack 显式持有所有原始文件 reader，确保成功、字幕异常、混音失败和
    # 视频写入失败等路径都能释放 FFmpeg 子进程，尤其避免 Windows 文件被占用。
    with ExitStack() as clip_stack:
        source_video_clip = clip_stack.enter_context(
            _open_video_clip_quietly(video_path)
        )
        voice_source_clip = clip_stack.enter_context(AudioFileClip(audio_path))
        video_clip = source_video_clip
        audio_clip = voice_source_clip.with_effects(
            [afx.MultiplyVolume(1.0 if params.voice_volume is None else params.voice_volume)]
        )

        def make_textclip(text):
            return subtitle_shaping.text_clip(
                TextClip,
                shaped_font=shaped_font,
                text=text,
                font=font_path,
                font_size=params.font_size,
            )

        if params.subtitle_enabled and subtitle_path and os.path.exists(subtitle_path):
            subtitles = moviepy_subtitles(subtitle_path)
            shaped_font = subtitle_shaping.video_font(
                font_path, (text for _, text in subtitles)
            )
            # 一次只给看一句话那么多。字幕文件里的一条是旁白的一个分句，念上
            # 六七秒、在屏幕上铺四五行是常事——那就成了一堵字墙，而且整段话从
            # 第一个字起就全摊在那里了。超过 subtitle_max_lines 行的那一条在
            # 这里切成几条，时间按字数摊开。
            #
            # 只在这里切，文件一个字节都不动：那个文件同时是每段画面停多久的
            # 唯一依据（``scene_manifest.narration_segments``），条数一变画面
            # 就和话对不上了。
            max_lines = int(getattr(params, "subtitle_max_lines", 0) or 0)
            before = len(subtitles)
            subtitles = subtitle_chunking.split_long_cues(
                subtitles, count_subtitle_lines, max_lines=max_lines
            )
            if len(subtitles) != before:
                logger.info(
                    f"  ⑥ subtitle lines on screen at once: {max_lines} "
                    f"({before} cues shown as {len(subtitles)})"
                )
            sub = clip_stack.enter_context(
                SubtitlesClip(
                    subtitles=subtitles,
                    encoding="utf-8",
                    make_textclip=make_textclip,
                )
            )
            text_clips = []
            for item in sub.subtitles:
                clip = create_text_clip(subtitle_item=item)
                text_clips.append(clip)
            video_clip = CompositeVideoClip([video_clip, *text_clips])
            clip_stack.callback(video_clip.close)

        bgm_enabled = bgm_service.should_use_bgm(
            params.bgm_type, params.bgm_volume
        )
        if not bgm_enabled and params.bgm_type:
            # 所有 BGM 来源共用这一条短路规则。音量不大于 0 时不能解析随机或
            # 自定义文件，也不能加载提供商返回的文件，避免无意义的 IO 和混音。
            logger.info(
                f"skipping background music because volume is not positive: "
                f"type={params.bgm_type}, volume={params.bgm_volume}"
            )

        # 提供商配乐可由任务编排层直接传入对应文件。None 表示沿用随机/自定义
        # BGM 解析，空字符串明确禁用本条 BGM；但任何来源都必须先通过通用音量规则。
        bgm_file = ""
        if bgm_enabled:
            bgm_file = (
                bgm_file_override
                if bgm_file_override is not None
                else get_bgm_file(
                    bgm_type=params.bgm_type,
                    bgm_file=params.bgm_file,
                )
            )
        bgm_mix_succeeded = True
        if bgm_file:
            try:
                bgm_effects = [afx.MultiplyVolume(params.bgm_volume)]
                # 服务内解析的随机/自定义音乐可能比成片短，需要循环铺满；任务层
                # 通过 override 传入的文件表示提供商已经完成时长适配。这里依据
                # 文件来源决定是否循环，避免今后每增加一个提供商都修改名称白名单。
                if bgm_file_override is None:
                    bgm_effects.append(afx.AudioLoop(duration=video_clip.duration))
                # Fade the complete playback timeline, not each source loop.
                bgm_effects.append(afx.AudioFadeOut(3))
                bgm_source_clip = clip_stack.enter_context(AudioFileClip(bgm_file))
                bgm_clip = bgm_source_clip.with_effects(bgm_effects)
                audio_clip = CompositeAudioClip([audio_clip, bgm_clip])
            except Exception:
                bgm_mix_succeeded = False
                # 记录完整堆栈和稳定上下文，便于区分文件解码、MoviePy 特效和
                # CompositeAudioClip 失败；文件内容与 API Key 不会进入日志。
                logger.exception(
                    f"failed to mix background music: type={params.bgm_type}, "
                    f"file={bgm_file}"
                )

        # 转场音效。这条片子根本没有剪辑点（只有一段画面）时，下面整段都不会
        # 执行；整条片子没选音效、每一段也都没自己挑过时同样不会执行，成片与
        # 本功能上线前逐字节一致。
        #
        # 音量仍然是整条片子一个值：每一段挑的是"响哪一声"，不是"响多大"。
        video_wide_sound = (
            str(params.transition_sound or "")
            if transition_sound_service.should_use_transition_sound(
                params.transition_sound, params.transition_sound_volume
            )
            else ""
        )
        cut_sounds: dict[str, List[float]] = {}
        if transition_sound_times and float(params.transition_sound_volume or 0) > 0:
            cut_sounds = _resolve_cut_sounds(
                list(transition_sound_times),
                list(transition_sound_names) if transition_sound_names else None,
                video_wide_sound,
            )
        for sound_file, times in cut_sounds.items():
            try:
                transition_sound_clips = _build_transition_sound_clips(
                    sound_file,
                    times,
                    float(params.transition_sound_volume),
                    float(video_clip.duration),
                )
                if transition_sound_clips:
                    audio_clip = CompositeAudioClip(
                        [audio_clip, *transition_sound_clips]
                    )
                    logger.info(
                        f"mixed transition sound at {len(transition_sound_clips)} cuts: "
                        f"file={os.path.basename(sound_file)}"
                    )
            except Exception:
                logger.exception(
                    "failed to mix transition sound: "
                    f"file={os.path.basename(sound_file)}"
                )

        final_video_clip = video_clip.with_audio(audio_clip)
        clip_stack.callback(final_video_clip.close)
        # 显式沿用输入音频的采样率；如果取不到，再回退 MoviePy 默认的 44100Hz。
        # 这样可以减少不同环境，尤其 Docker 中再次重采样带来的音质波动。
        output_audio_fps = int(getattr(audio_clip, "fps", 0) or 44100)
        with _stage_heartbeat("final video render"):
            _write_videofile_with_codec_fallback(
                final_video_clip,
                output_file=output_file,
                codec=_get_configured_video_codec(),
                atomic_output=True,
                audio_codec=audio_codec,
                audio_fps=output_audio_fps,
                audio_bitrate=audio_bitrate,
                temp_audiofile_path=_get_temp_audio_dir(output_dir),
                threads=params.n_threads or 2,
                logger=None,
                fps=fps,
            )
        return bgm_mix_succeeded


def _rendered_clip_is_usable(video_file: str) -> bool:
    """这段已经渲好的片段能不能直接拿来用。

    只看"文件在不在"不够：上一次渲染可能在写出途中被打断,留下一个能打开
    目录项、却解码不出来的文件。真正打开一次再读时长比重编码便宜两个数量
    级,而把一个坏文件交给渲染器会让整条片子在拼接阶段才失败。
    """
    if not os.path.isfile(video_file) or os.path.getsize(video_file) <= 0:
        return False
    clip = None
    try:
        clip = _open_video_clip_quietly(video_file)
        return float(clip.duration or 0.0) > 0
    except Exception as exc:
        logger.warning(
            f"discarding an unreadable rendered clip: "
            f"{os.path.basename(video_file)} ({exc})"
        )
        return False
    finally:
        if clip is not None:
            close_clip(clip)


# 放大幅度：每秒约 3%，由整段时长决定终点倍率。
_IMAGE_ZOOM_RATE_PER_SECOND = 0.03
# 运镜算法的版本号。它进输出文件名，所以换了采样方式之后，磁盘上那些按老算法
# 渲出来的（会抖的）片段不会被当成"已经渲好了"而继续播。
_IMAGE_ZOOM_SAMPLING_REVISION = "subpixel-bicubic-1"


def _zoom_image_clip(clip, clip_duration):
    """缓慢放大一张图片，而且放大过程中画面不能抖。

    ``clip.resized(lambda t: ...)`` 每帧把画幅重算成 ``int(w * z(t))``，
    合成时再按 ``int((W - w) / 2)`` 居中。画幅每长 1 像素，中心就移动半像素，
    而截断会把相邻两帧算到同一个偏移上——于是画面一边放大一边左右抖一个像素。
    改成在固定画布上采样一个亚像素窗口：输出尺寸始终不变，不需要重新居中，
    窗口边界按小数移动。这和 ``video_effects.zoom_still_frame`` 是同一套理由。

    The naive form recomputes the frame size as ``int(w * z(t))`` every frame
    and the composite then centres it with ``int((W - w) / 2)``. A one-pixel
    size step moves the centre by half a pixel, which truncates onto the same
    offset as the frame before — so the picture jitters left and right by a
    pixel while it grows. Sampling a sub-pixel window out of a fixed-size
    canvas keeps the output size constant, re-centres nothing, and moves the
    window's edges in fractions of a pixel.
    """
    duration = max(float(clip_duration), 1e-3)
    span = _IMAGE_ZOOM_RATE_PER_SECOND * duration

    def sample_zoomed_frame(get_frame, current_time: float):
        progress = min(max(current_time / duration, 0.0), 1.0)
        sampled = video_effects.zoom_still_frame(
            get_frame(current_time), 1.0 + span * progress
        )
        # BICUBIC 会在硬边两侧过冲。颜色帧是 uint8，Pillow 自己截断了；遮罩帧是
        # 浮点的，过冲出 [0, 1] 会让透明边缘在合成时出现一圈亮边或暗边。
        if sampled.ndim == 2:
            return np.clip(sampled, 0.0, 1.0)
        return sampled

    return clip.transform(sample_zoomed_frame, apply_to=["mask"])


# "varied" 在这五种里挑。顺序不要改：挑哪一种是按图的内容算出来的下标。
_VARIED_MOVES = (
    ImageMotion.zoom,
    ImageMotion.zoom_out,
    ImageMotion.pan_right,
    ImageMotion.pan_left,
    ImageMotion.zoom_top,
)
# 横移时画面放大这么多，左右才有余量可以移。
_PAN_ZOOM = 1.12
# 新加的这几种运镜的算法版本，和 _IMAGE_ZOOM_SAMPLING_REVISION 是同一个用途。
_IMAGE_MOVE_REVISION = "moves-1"


def _move_amount(duration: float) -> float:
    """推拉的幅度：停得越久推得越多，但不超过 16%。"""
    return min(0.16, 0.05 + 0.025 * float(duration))


def _move_image_clip(clip, clip_duration, motion: ImageMotion):
    """推近、拉远、横移——``_zoom_image_clip`` 之外的那几种运镜。

    "varied" 按图的内容在 ``_VARIED_MOVES`` 里挑一种：同一张图每次挑到的都是
    同一种，所以重渲不会让一段画面换一种动法；不同的图大致平均地分到五种。
    """
    motion = ImageMotion(motion)
    if motion == ImageMotion.varied:
        picked = int(hashlib.sha256(clip.get_frame(0).tobytes()).hexdigest(), 16)
        motion = _VARIED_MOVES[picked % len(_VARIED_MOVES)]
    if motion == ImageMotion.zoom:
        return _zoom_image_clip(clip, clip_duration)

    duration = max(float(clip_duration), 1e-3)
    amount = _move_amount(duration)

    def window(progress: float):
        if motion == ImageMotion.zoom_out:
            return 1.0 + amount * (1.0 - progress), 0.5, 0.5
        if motion == ImageMotion.pan_right:
            return _PAN_ZOOM, progress, 0.5
        if motion == ImageMotion.pan_left:
            return _PAN_ZOOM, 1.0 - progress, 0.5
        # zoom_top：推向画面上三分之一——人脸多半在那儿。
        return 1.0 + amount * progress, 0.5, 0.3

    def sample_moved_frame(get_frame, current_time: float):
        progress = min(max(current_time / duration, 0.0), 1.0)
        scale, focus_x, focus_y = window(progress)
        sampled = video_effects.move_still_frame(
            get_frame(current_time), scale, focus_x, focus_y
        )
        if sampled.ndim == 2:
            return np.clip(sampled, 0.0, 1.0)
        return sampled

    return clip.transform(sample_moved_frame, apply_to=["mask"])


def _image_zoom_video_path(
    image_path: str, clip, clip_duration, motion: ImageMotion
) -> str:
    """图片片段的内容寻址输出路径。

    时长会改变渲染结果，所以它和图片内容一起进文件名；同一张图在不同任务里
    可能被并发渲染，所以写出时先落临时文件再 ``os.replace``——这个路径上出现
    的文件一定是完整的。
    """
    digest = hashlib.sha256(os.fsencode(os.path.abspath(image_path)))
    frame = clip.get_frame(0)
    digest.update(str(frame.shape).encode())
    digest.update(frame.tobytes())
    if clip.mask is not None:
        digest.update(clip.mask.get_frame(0).tobytes())
    return os.path.join(
        os.path.dirname(image_path),
        f"{digest.hexdigest()}{image_clip_suffix(clip_duration, motion)}",
    )


def image_clip_suffix(clip_duration, image_motion: ImageMotion) -> str:
    """图片片段文件名里"内容哈希"之后的那一截：``.<运镜>-<时长哈希>.mp4``。

    单独拎出来是为了让"这个片段是按现在的设置渲的吗"这个问题能在不打开
    文件、不读图片的情况下回答。素材阶段重跑时要靠它认出上一轮已经渲好的
    片段：时长或运镜一改，后缀就不一样，旧片段自然不会被当成答案。

    Split out so that "was this clip rendered with the current settings?" can
    be answered without opening the file or decoding the image. A resumed
    materials stage uses it to recognise the clips an earlier run already
    paid for: change the duration or the motion and the suffix changes with
    it, so the old clips stop matching on their own.
    """
    motion = ImageMotion(image_motion)
    # 静止模式的画面和运镜算法无关，别让它的缓存跟着一起作废白渲一遍。
    identity = str(clip_duration)
    if motion == ImageMotion.zoom:
        identity = f"{identity}|{_IMAGE_ZOOM_SAMPLING_REVISION}"
    elif motion != ImageMotion.static:
        identity = f"{identity}|{_IMAGE_MOVE_REVISION}"
    duration_identity = hashlib.sha256(identity.encode()).hexdigest()[:16]
    return f".{motion.value}-{duration_identity}.mp4"


def rendered_clip_is_usable(video_file: str) -> bool:
    """上一轮渲好的片段现在还能直接用吗（存在、完整、能解）。"""
    return _rendered_clip_is_usable(video_file)


def render_image_zoom_video(
    image_path: str, clip_duration: int = 5, image_motion: ImageMotion = ImageMotion.zoom
) -> str:
    """
    将单张图片渲染为静止或缓慢放大的 mp4 片段，返回输出文件路径。

    local 素材预处理和 OpenAI 兼容文生图素材共用这段"图片 → 片段"渲染
    逻辑：默认保留每秒约 3% 的动态放大，静止模式只固定播放时长。
    此设置与片段转场独立。渲染异常由调用方按各自素材源的失败约定处理。
    """
    motion = ImageMotion(image_motion)
    clip, _ = _open_image_clip_with_fallback(image_path)
    clip = clip.with_duration(clip_duration).with_position("center")
    temp_path = ""
    try:
        # 输出名已经按"图片内容 + 时长 + 运镜"寻址，所以同样的请求第二次来时
        # 那个文件就已经是正确答案，重编码一遍只是把同样的字节再写一次。
        # 时间线把 12 段画面铺满旁白时会对每一段各请求一次,一次 7 秒的重编码
        # 乘以 12 就是用户在渲染开始前白等的一分半钟。
        #
        # The output name already addresses the image content, the duration and
        # the motion, so a repeat request has its answer on disk; re-encoding
        # only rewrites the same bytes. Laying twelve pictures across a
        # narration asks once per picture, and a 7s re-encode each is a minute
        # and a half of waiting before the render even starts.
        existing = _image_zoom_video_path(image_path, clip, clip_duration, motion)
        if _rendered_clip_is_usable(existing):
            logger.debug(f"reusing the rendered image clip: {os.path.basename(existing)}")
            return existing
        # 放大模式在固定画幅内做亚像素采样，静止模式保留原始构图及透明背景处理。
        if motion == ImageMotion.zoom:
            image_clip = _zoom_image_clip(clip, clip_duration)
        elif motion == ImageMotion.static:
            image_clip = clip
        else:
            image_clip = _move_image_clip(clip, clip_duration, motion)

        # Optionally, create a composite video clip containing the zoomed clip.
        # This is useful if you want to add other elements to the video.
        final_clip = CompositeVideoClip([image_clip], bg_color=(0, 0, 0))
        try:
            video_file = existing
            descriptor, temp_path = tempfile.mkstemp(
                prefix=".image-zoom-",
                suffix=".mp4",
                dir=os.path.dirname(os.path.abspath(video_file)),
            )
            os.close(descriptor)
            final_clip.write_videofile(
                temp_path, fps=30, logger=None, ffmpeg_params=_BT709_FFMPEG_PARAMS
            )
        finally:
            close_clip(final_clip)
        os.replace(temp_path, video_file)
        temp_path = ""
        return video_file
    finally:
        close_clip(clip)
        if temp_path:
            delete_files(temp_path)


def preprocess_video(
    materials: List[MaterialInfo], clip_duration=4, image_motion: ImageMotion = ImageMotion.zoom
):
    # WebUI 在某些二次生成场景下可能传入空素材列表，这里直接返回空结果，避免抛出 NoneType 异常。
    if not materials:
        return []

    # 仅返回通过预处理校验的素材，避免低分辨率图片继续进入后续的视频合成流程。
    valid_materials = []
    local_videos_dir = utils.storage_dir("local_videos", create=True)

    for material in materials:
        if not material.url:
            continue

        try:
            material_source_path = file_security.resolve_path_within_directory(
                local_videos_dir, material.url
            )
        except ValueError as exc:
            # local video_source 的素材路径来自 API 参数，必须限制在专用素材目录。
            # 允许用户传文件名，也兼容历史返回的绝对路径，但不允许逃逸到系统
            # 其他目录，避免任意文件读取或通过 MoviePy 探测本地敏感文件。
            logger.warning(
                f"skip unsafe local material: {material.url}, "
                f"local_videos_dir: {local_videos_dir}, error: {str(exc)}"
            )
            continue

        ext = utils.parse_extension(material_source_path)
        is_image = ext in const.FILE_TYPE_IMAGES
        try:
            # 图片素材直接按图片方式读取，避免先走 VideoFileClip 误判后触发不稳定的回退分支。
            if is_image:
                clip, material_source_path = _open_image_clip_with_fallback(
                    material_source_path
                )
            else:
                clip = _open_video_clip_quietly(material_source_path)
        except Exception:
            # 非标准扩展名或探测失败时再回退到图片模式，兼容历史上直接传本地图片路径的情况。
            try:
                clip, material_source_path = _open_image_clip_with_fallback(
                    material_source_path
                )
                # The successful decoder determines the material kind, even
                # when the uploaded filename has a video or unknown suffix.
                is_image = True
            except Exception as exc:
                logger.warning(
                    f"skip unreadable local material: {material.url}, error: {str(exc)}"
                )
                continue
        try:
            width = clip.size[0]
            height = clip.size[1]
            if not is_material_resolution_acceptable(width, height):
                logger.warning(
                    f"low resolution material: {width}x{height}, minimum "
                    f"{_MIN_MATERIAL_DIMENSION}x{_MIN_MATERIAL_DIMENSION} required "
                    f"(tolerance {_MIN_DIMENSION_TOLERANCE}px)"
                )
                # 探测到低分辨率素材后立即关闭资源，并且不要把该素材返回给后续流程。
                close_clip(clip)
                continue

            if is_image:
                logger.info(f"processing image: {material_source_path}")
                # 探测尺寸时已经打开过一次素材，这里先释放探测句柄，再渲染
                # 用于导出的图片片段。
                close_clip(clip)
                video_file = render_image_zoom_video(
                    material_source_path, clip_duration, image_motion=image_motion
                )
                material.url = video_file
                logger.success(f"image processed: {video_file}")
            else:
                # 普通视频素材只需要读取尺寸做校验，校验完成后立即释放句柄即可。
                close_clip(clip)
                # Update url to the resolved absolute path so that downstream
                # stages (combine_videos) can open the file without re-resolving.
                material.url = material_source_path
        except Exception:
            close_clip(clip)
            raise

        valid_materials.append(material)

    return valid_materials
