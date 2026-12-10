import json
import math
import os
import re
import socket
import tempfile
import threading
import time
from concurrent.futures import CancelledError, Future, ThreadPoolExecutor
from functools import partial
from os import path
from uuid import uuid4

from loguru import logger

from app.config import config
from app.models import const
from app.models.schema import VideoConcatMode, VideoParams
from app.services import bgm as bgm_service
from app.services import finishing
from app.services import recording
from app.services import (
    codex_image,
    codex_oauth,
    elevenlabs_music,
    generation_progress,
    infistar_video,
    jalapeno_video,
    llm,
    loomloom,
    material,
    metaso_minimax,
    muapi,
    ofox,
    scene_manifest,
    sonilo,
    subtitle,
    task_artifacts,
    timeline,
    twelvelabs,
    video,
    volcengine_seedance,
    voice,
)
from app.services import upload_post
from app.services import state as sm
from app.utils import file_security, utils
from app.utils.subtitle_writer import staged_subtitle_file


# 发布请求最长可等待数分钟，不能继续占用视频生成任务的并发名额。
# 固定大小的线程池将发布吞吐限制在可控范围内，同时让视频产物生成后
# 立即进入完成状态。
_cross_post_executor = ThreadPoolExecutor(
    max_workers=2,
    thread_name_prefix="mpt-cross-post",
)
_cross_post_max_pending_tasks = max(
    1,
    int(config.app.get("upload_post_max_pending_tasks", 10)),
)
_cross_post_slots = threading.BoundedSemaphore(_cross_post_max_pending_tasks)
_cross_post_registry_lock = threading.RLock()
_cross_post_futures: dict[str, Future] = {}
_cross_post_process_owner = f"{socket.gethostname()}:{os.getpid()}:{uuid4().hex}"
_ACTIVE_CROSS_POST_STATES = {
    const.CROSS_POST_STATE_PENDING,
    const.CROSS_POST_STATE_PROCESSING,
}
_CROSS_POST_STATE_WRITE_ATTEMPTS = 3
_CROSS_POST_STATE_RETRY_DELAY_SECONDS = 0.1
_TASK_FAILURE_STATE_WRITE_ATTEMPTS = 3
_TASK_FAILURE_STATE_RETRY_DELAY_SECONDS = 0.1
_LOOMLOOM_STATE_WRITE_ATTEMPTS = 3
_LOOMLOOM_STATE_RETRY_DELAY_SECONDS = 0.1
_INTERRUPTED_CROSS_POST_ERROR = (
    "cross-posting was interrupted before the process completed"
)
# Map upload-post platform ids to the social platform names llm.py accepts.
_CROSS_POST_SOCIAL_PLATFORMS = {
    "tiktok": "tiktok",
    "instagram": "instagram_reels",
    "facebook": "facebook_reels",
}
# 视频配乐服务只需实现 ``is_enabled`` 和 ``generate_bgm``。供应商差异集中在
# 文件扩展名、领域异常和 WebUI 警告代码；任务编排、0 音量短路及失败降级
# 全部复用同一路径，避免后续新增供应商时维护多份相似流程。
_VIDEO_MUSIC_PROVIDERS = {
    "sonilo": {
        "service": sonilo,
        "error_type": sonilo.SoniloError,
        "suffix": ".m4a",
        "warning_code": "sonilo_bgm_failed",
        "display_name": "Sonilo",
    },
    "elevenlabs": {
        "service": elevenlabs_music,
        "error_type": elevenlabs_music.ElevenLabsMusicError,
        "suffix": ".mp3",
        "warning_code": "elevenlabs_bgm_failed",
        "display_name": "ElevenLabs",
    },
}


_SUPPORTED_VIDEO_SOURCES = frozenset({
    "pexels", "pixabay", "coverr", "local", "wavespeed",
    "volcengine_seedance", "ofox", "metaso_minimax", "muapi",
    "loomloom", "openai_image", "codex_image", "infistar", "jalapeno",
})


def _get_video_music_prompt(params: VideoParams) -> str:
    """
    读取当前视频配乐供应商实际使用的提示词。

    新任务统一使用供应商无关字段；旧 Sonilo CLI 参数和历史任务仍可能只有
    ``sonilo_bgm_prompt``，因此仅在 Sonilo 通用字段为空时读取旧字段。
    """
    prompt = str(params.video_music_prompt or "").strip()
    if params.bgm_type == "sonilo" and not prompt:
        prompt = str(params.sonilo_bgm_prompt or "").strip()
    return prompt


def is_task_busy(task: dict | None) -> bool:
    """判断任务是否仍在生成或发布，供所有删除入口复用。"""
    if not task:
        return False

    state = task.get("state")
    try:
        state = int(state)
    except (TypeError, ValueError):
        # The function's own docstring promises to treat unparseable
        # states as busy, so the delete API keeps a task that we
        # cannot reason about. Returning False here would let
        # delete_video() cancel a task that is still running or
        # cross-posting whenever an older Redis snapshot or a
        # legacy call site stored the state as a string.
        return True

    # 视频生成和跨平台发布都可能继续读取任务目录。统一视为忙碌状态，
    # 可以避免 API 与 WebUI 分别维护规则后出现一个允许删除、另一个禁止
    # 删除的不一致行为。
    return (
        state == const.TASK_STATE_PROCESSING
        or task.get("cross_post_state") in _ACTIVE_CROSS_POST_STATES
    )


def _register_cross_post_future(task_id: str, future: Future) -> None:
    """登记当前进程持有的发布 Future，供启动恢复和测试判断真实运行状态。"""
    with _cross_post_registry_lock:
        _cross_post_futures[task_id] = future


def _unregister_cross_post_future(task_id: str, future: Future | None = None) -> None:
    """仅移除匹配的 Future，避免旧回调误删同任务后续注册的新工作。"""
    with _cross_post_registry_lock:
        current = _cross_post_futures.get(task_id)
        if current is None or (future is not None and current is not future):
            return
        _cross_post_futures.pop(task_id, None)


def _is_cross_post_active_in_process(task_id: str) -> bool:
    """判断当前进程是否仍持有未结束的发布任务。"""
    with _cross_post_registry_lock:
        future = _cross_post_futures.get(task_id)
        return future is not None and not future.done()


def _is_windows_process_alive(process_id: int) -> bool:
    """通过只读 Win32 API 判断进程状态，避免用 os.kill 误终止进程。"""
    import ctypes

    process_query_limited_information = 0x1000
    still_active = 259
    error_access_denied = 5
    error_invalid_parameter = 87
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    # ctypes 默认把未声明的返回值当作 32 位 int。Windows 64 位进程句柄可能
    # 因此被截断，必须显式声明 Win32 函数签名后再调用。
    kernel32.OpenProcess.argtypes = [ctypes.c_ulong, ctypes.c_int, ctypes.c_ulong]
    kernel32.OpenProcess.restype = ctypes.c_void_p
    kernel32.GetExitCodeProcess.argtypes = [
        ctypes.c_void_p,
        ctypes.POINTER(ctypes.c_ulong),
    ]
    kernel32.GetExitCodeProcess.restype = ctypes.c_int
    kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
    kernel32.CloseHandle.restype = ctypes.c_int
    handle = kernel32.OpenProcess(
        process_query_limited_information,
        False,
        process_id,
    )
    if not handle:
        error_code = ctypes.get_last_error()
        if error_code == error_invalid_parameter:
            return False
        if error_code == error_access_denied:
            # 进程存在但当前用户无查询权限时，必须保守地视为存活，避免错误
            # 回收其它账户正在执行的发布任务。
            return True
        logger.warning(
            "failed to open cross-post owner process on Windows, "
            f"process_id: {process_id}, error_code: {error_code}"
        )
        return True

    try:
        exit_code = ctypes.c_ulong()
        if not kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code)):
            error_code = ctypes.get_last_error()
            logger.warning(
                "failed to read cross-post owner process state on Windows, "
                f"process_id: {process_id}, error_code: {error_code}"
            )
            return True
        return exit_code.value == still_active
    finally:
        kernel32.CloseHandle(handle)


def _is_cross_post_owner_alive(owner: str | None) -> bool:
    """判断持久化发布任务的本机进程是否仍存在。"""
    if not owner:
        return False

    try:
        hostname, process_id_text, _ = owner.split(":", 2)
        process_id = int(process_id_text)
    except (TypeError, ValueError):
        logger.warning(f"invalid cross-post owner metadata: {owner}")
        return False

    # 无法可靠探测其它主机上的进程。共享 Redis 的多主机部署中必须保守地
    # 视为仍在运行，避免当前节点误删另一节点正在读取的视频文件。
    if hostname != socket.gethostname():
        return True

    # 当前进程内是否仍有真实发布工作，已经由 Future 注册表准确判断。运行到
    # 这里说明注册表中没有对应 Future，即使 owner 与当前进程完全一致，也应
    # 视为已中断；这可以覆盖终态写入持续失败、Future 已结束的场景。
    if process_id == os.getpid():
        return False

    # Windows 的 os.kill(pid, 0) 与 POSIX 语义不同，可能直接终止目标进程。
    # 使用只申请查询权限的 Win32 API，不向目标进程发送任何信号。
    if os.name == "nt":
        return _is_windows_process_alive(process_id)

    try:
        os.kill(process_id, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError as exc:
        logger.warning(
            f"failed to inspect cross-post owner process, owner: {owner}, error: {exc}"
        )
        return True
    return True


def _mark_task_failed(
    task_id: str,
    stage: str,
    error: str,
    details: dict | None = None,
) -> dict:
    """记录结构化失败信息，并保留任务失败前已经到达的进度。"""
    existing_task = None
    try:
        existing_task = sm.state.get_task(task_id)
    except Exception as exc:
        logger.warning(f"failed to read task state before failure update: {exc}")

    # 具体服务函数通常比编排层拥有更准确的错误原因。后续的空结果检查
    # 不能再用通用文案覆盖它，否则 API 调用方仍然只能看到模糊信息。
    if (
        existing_task
        and existing_task.get("state") == const.TASK_STATE_FAILED
        and existing_task.get("error")
    ):
        return existing_task

    message = str(error or "unknown task error").strip()
    progress = int((existing_task or {}).get("progress", 0) or 0)
    logger.error(f"task failed, task_id: {task_id}, stage: {stage}, error: {message}")
    failure = {
        "task_id": task_id,
        "state": const.TASK_STATE_FAILED,
        "progress": progress,
        "failed_stage": stage,
        "error": message,
    }
    # 某些外部任务已经创建了可用于恢复或排障的远端 ID。失败状态需要保留
    # 这些非敏感字段，但不能允许调用方覆盖统一的状态、进度和错误结构。
    # Keep completed batch outputs in both the persisted state and the direct
    # return value used by the CLI. These fields are reset before a new attempt.
    failure_details = {
        key: existing_task[key]
        for key in ("error_key", "error_params", "videos", "combined_videos", "warnings", "failed_video_index",
                    "generation_activity", "generation_started_at", "generation_submitted_at")
        if existing_task and key in existing_task
    }
    failure_details.update({
        key: value for key, value in dict(details or {}).items() if key not in failure
    })
    failure.update(failure_details)
    fields = {key: value for key, value in failure.items() if key != "task_id"}
    for attempt in range(_TASK_FAILURE_STATE_WRITE_ATTEMPTS):
        try:
            if attempt == 0:
                sm.state.update_task(task_id, **fields)
            else:
                # A lost acknowledgement may mean the first write succeeded.
                # Patch only an existing record so retries cannot revive a task
                # that the user has since deleted.
                sm.state.patch_task(task_id, **fields)
            break
        except Exception as exc:
            if attempt + 1 == _TASK_FAILURE_STATE_WRITE_ATTEMPTS:
                logger.exception(
                    f"failed to persist task failure, task_id: {task_id}, error: {exc}"
                )
            else:
                time.sleep(_TASK_FAILURE_STATE_RETRY_DELAY_SECONDS)
    # A state outage must not discard the only completed-file snapshot held by
    # the caller. Return it even when all bounded persistence attempts fail.
    return failure


def _stage_progress_reporter(task_id: str, stage_start: float, stage_end: float):
    """
    返回一个回调，把阶段内 0~1 的完成比例换算成任务进度并写入状态。

    流水线原先只在阶段边界更新进度，下载素材和处理片段这类耗时阶段期间
    进度条完全不动，用户无法区分仍在运行与已经卡死。进度只是展示信息：
    比例无法解析时忽略，状态后端写入失败时只记录日志，不能因此中断下载或
    合成。
    """

    def report(fraction) -> None:
        try:
            fraction = max(0.0, min(1.0, float(fraction)))
        except (TypeError, ValueError):
            return
        try:
            sm.state.update_task(
                task_id,
                state=const.TASK_STATE_PROCESSING,
                progress=stage_start + (stage_end - stage_start) * fraction,
            )
        except Exception as exc:
            logger.warning(
                f"failed to update task progress: task_id={task_id}, "
                f"error={type(exc).__name__}, detail={exc}"
            )

    return report


def reviews_prompts_first(params, app_config=None) -> bool:
    """这条任务要不要先停下来让用户看提示词，再去出图。

    出图是整条流水线里最慢最贵的一步：本机一张要几分钟，按张计费的源按张
    烧钱。以前用户第一次看到提示词是在图全画完之后——那时候改一个字意味着
    整批重画。打开这个开关，流水线跑到字幕就停，编辑器里摆好每一段的位置
    和它**将要**画的提示词，用户改完点头再开画。

    只对文生图的源成立。库存素材（Pexels 等）搜一次又快又不要钱，多一道
    确认只是多一次点击。

    没设过就是打开的：这是现在推荐的做法。已经在 config.toml 里写了值的
    用户不受影响——那是他自己选的。

    Drawing is the slowest, most expensive step, and the prompts used to be
    visible only once every picture existed. Generated-image sources only:
    a stock search is fast and free, so the extra confirmation would just be
    an extra click. Unset means on, which is the recommended flow; a value
    already written in config.toml is the user's own choice and is kept.
    """
    source = str(getattr(params, "video_source", "") or "")
    if source not in material.GENERATED_IMAGE_SOURCES:
        return False
    if getattr(params, "scene_plan", None):
        # 外面写好的分镜：场景要照它摆，照片要在开画之前挑。
        return True
    if getattr(params, "consistent_cast", False):
        # The cast is approved before anything is drawn, so the run has to
        # stop where nothing has been.
        return True
    settings = config.ui if app_config is None else app_config
    value = settings.get("review_prompts_before_images")
    if value is None:
        return True
    return bool(value)


def _resumed_audio(task_id, resumed: dict, start_from: str) -> tuple[str, float]:
    """
    从任务清单读回配音文件与时长，供 ``start_from`` 跳过配音阶段时使用。

    时长以文件为准：清单里的数字可能来自上一轮，而用户完全可以在审片期间
    把配音换掉。文件探测失败时才退回清单值，两者都拿不到就返回 0，由调用方
    给出明确错误而不是带着错误的时间基准去渲染。
    """
    recorded = resumed.get("audio_file")
    if not recorded:
        # 清单里没写配音，但盘上可能就躺着。素材阶段半路失败的任务以前就是
        # 这样：配音、字幕都出完了，清单却只在素材阶段**全部成功之后**才写，
        # 于是那条任务连"从素材接着跑"都做不到，只能整条重来。
        #
        # The manifest may have no narration recorded while the file is right
        # there on disk: a task that died inside the materials stage had its
        # narration and subtitles finished, but the manifest was only written
        # once materials fully succeeded, so the run could not even be
        # resumed from materials and had to start over from the script.
        fallback = path.join(utils.task_dir(task_id), "audio.mp3")
        if path.isfile(fallback):
            logger.info(
                f"the manifest has no narration recorded; using the one on "
                f"disk: {fallback}"
            )
            recorded = fallback
    try:
        audio_file = scene_manifest.resolve_task_file(task_id, recorded)
    except scene_manifest.SceneError as exc:
        logger.warning(
            f"cannot resume at {start_from!r}, task_id: {task_id}, audio: {exc}"
        )
        return "", 0.0

    duration = 0.0
    try:
        duration = float(voice.get_audio_duration(audio_file) or 0.0)
    except Exception as exc:
        logger.warning(f"failed to measure resumed narration duration: {exc}")
    if duration <= 0:
        try:
            duration = float(resumed.get("audio_duration") or 0.0)
        except (TypeError, ValueError):
            duration = 0.0
    if duration <= 0:
        logger.warning(f"resumed narration has no usable duration: {audio_file}")
        return "", 0.0
    return audio_file, duration


def _llm_override_kwargs(params) -> dict:
    """``{"app_config": snapshot}`` when this task names its own provider.

    Resolved from `params`, which is this task's own object, so two tasks
    running at once cannot affect each other's choice and nothing global is
    mutated.

    Empty when the task named no provider, and then the call is made exactly as
    it always was: the LLM service falls back to `config.app` itself. That
    keeps the default path — and everything that depends on its call
    signature — unchanged, and confines the new behaviour to runs that asked
    for it.
    """
    provider = str(getattr(params, "llm_provider", "") or "").strip()
    model = str(getattr(params, "llm_model", "") or "").strip()
    if not provider and not model:
        return {}
    return {"app_config": llm.resolve_llm_app_config(provider, model)}


def generate_script(task_id, params):
    logger.info("\n\n## generating video script")
    video_script = params.video_script.strip()
    if not video_script:
        video_script = llm.generate_script(
            video_subject=params.video_subject,
            language=params.video_language,
            paragraph_number=params.paragraph_number,
            video_script_prompt=params.video_script_prompt,
            custom_system_prompt=params.custom_system_prompt,
            **_llm_override_kwargs(params),
        )
    else:
        logger.debug(f"video script: \n{video_script}")

    if not video_script:
        _mark_task_failed(task_id, "script", "failed to generate video script")
        return None

    return video_script


def resolve_image_prompt_template(params) -> str:
    """这次生成到底用哪个画风模板。

    任务自己记下的优先，没记过才读 config.toml。顺序不能颠倒：配置是"现在"
    的设置，而一个任务从出片到审片之间可能过了很久，中间换过风格；审片时
    重生成一张图还跑在另一个进程里，读到的是它启动时载入的那一份配置。
    漫画风的片子因此补出过一张油画——这个函数就是为了让那件事不再发生。

    The task's own record wins; the config is only the fallback. The order
    matters: the config is the *current* setting, and a task may be reviewed
    long after it was made, from another process holding its own loaded copy.
    """
    pinned = str(getattr(params, "image_prompt_template", "") or "").strip()
    if pinned:
        return pinned
    return str(config.app.get("openai_image_prompt_template", "") or "").strip()


def pin_image_prompt_template(params) -> str:
    """把这次真正用的画风模板写回 params，使它跟着任务一起落盘。

    只在文生图的素材源上做，而且只在参数还没带模板时做：用户显式提交的
    模板不能被配置覆盖。写回之后 ``save_script_data`` 会把它存进 script.json,
    审片和重生成都从那里读,不再问"现在"的配置。
    """
    if str(getattr(params, "video_source", "") or "") not in (
        material.GENERATED_IMAGE_SOURCES
    ):
        return ""
    template = resolve_image_prompt_template(params)
    if template and not str(
        getattr(params, "image_prompt_template", "") or ""
    ).strip():
        params.image_prompt_template = template
        logger.info(f"image style pinned to this task: template={template!r}")
    return template


def pin_image_model(params) -> str:
    """The image server's model this video is drawn with, written into its
    params like its style (``pin_image_prompt_template``): a redraw weeks
    later draws with the model the video was made with, not whatever
    config.toml says by then. Only for pictures drawn by the image server."""
    if str(getattr(params, "video_source", "") or "") != "openai_image":
        return ""
    model = str(getattr(params, "image_model", "") or "").strip() or str(
        config.app.get("openai_image_model", "") or "").strip()
    if model and not str(getattr(params, "image_model", "") or "").strip():
        params.image_model = model
        logger.info(f"image model pinned to this task: {model!r}")
    return model


def generate_terms(task_id, params, video_script):
    logger.info("\n\n## generating video terms")
    video_terms = params.video_terms
    # 这组词是不是真的逐句对齐了。不能直接看开关：用户自己填了关键词时
    # 逐句分支根本没跑，模型调用失败时它也没产出,两种情况下的词都没有
    # 对齐性质,下面的语义重排该照常执行。
    aligned_per_line = False
    if not video_terms and getattr(params, "align_terms_to_narration", False):
        # 逐句生成：先按旁白断句，再让模型逐句说"这句话该配什么画面"。
        #
        # 默认那条路给整篇脚本要固定 5 或 8 个主题词，下游却按下标把第 i 个
        # 词配给第 i 句旁白——两边条数根本不相等，错配是必然的。这里让条数
        # 由句子数决定，配对在构造上就是对的。
        #
        # 失败时不静默回退到旧逻辑：那会让用户以为逐句生成生效了，实际拿到
        # 的还是错配的结果。下面的空值检查会把任务明确判失败。
        # 一张图配一整句话，还是配逗号切出来的半句。配音和字幕按半句走
        # （它们要的就是这么细），画面按整句走：一句话是一个完整的意思，
        # 一张图画的就该是一个完整的意思。一条真片子里 13 句被切成 29 段，
        # 其中 16 段是 "in Texas"、"Your laptop" 这样念不到一秒的碎片。
        #
        # 时间线那边用同一个函数把每句占的那几条字幕合回去，所以这里改了
        # 条数，画面照样精确对着声音。
        spoken = utils.remove_pause_tags(video_script)
        if getattr(params, "one_picture_per_sentence", True):
            # 一张图最多停多久。按整句出图时，长句会让一张静图在屏幕上干停
            # 十几秒——实测最长的一句 18.6 秒。超过上限的句子拆回分句，每段
            # 各一张图：同步不变，定格变短。
            cap = getattr(params, "max_image_scene_duration", 0.0) or 0.0
            narration_lines = [
                text
                for text, _ in utils.split_narration_into_sentences(
                    spoken, max_seconds=cap
                )
            ]
            logger.info(
                f"one picture per sentence: {len(narration_lines)} sentences "
                f"from {len(utils.split_string_by_punctuations(spoken))} "
                "narration lines"
                + (
                    f", holding no picture longer than {float(cap):.1f}s"
                    if cap
                    else ""
                )
            )
        else:
            narration_lines = utils.split_string_by_punctuations(spoken)
        # 文生图的素材源直接吃这段文字当提示词，所以要的是一整句画面描述,
        # 里面带上主题和这一句在讲什么；库存素材源拿它去搜索,要的是短查询。
        # 用同一个函数的两种产物,而不是让文生图也只拿到两三个词——那样模型
        # 看不到上下文,画出来的东西经常属于片子的别处。
        #
        # A generated-image source uses this text as the prompt itself, so it
        # wants a full visual sentence carrying the subject and what this line
        # is about. A stock source searches with it, so it wants a short query.
        wants_visual_prompt = (
            params.video_source in material.GENERATED_IMAGE_SOURCES
        )
        # 风格词是拼在描述后面的，所以写描述时就要知道最终是什么画风：
        # 火柴人那套预设要的是"一个小人在做某件事"，描述却写了张大脑扫描图
        # 的话，两半会互相打架。
        style_template = (
            resolve_image_prompt_template(params) if wants_visual_prompt else ""
        )
        try:
            video_terms = llm.generate_terms_per_line(
                video_subject=params.video_subject,
                narration_lines=narration_lines,
                visual_prompt=wants_visual_prompt,
                image_style=style_template,
                **_llm_override_kwargs(params),
            )
        except llm.TermGenerationError as exc:
            # 供应商自己说了原因，原样送到界面上。只报一句"failed to generate
            # video search terms" 的话，用户既不知道哪里坏了，也不知道要改
            # 什么——而答案("ollama: model_name is not set")就在手上。
            _mark_task_failed(
                task_id,
                "terms",
                f"cannot write one picture per narration line: {exc}. "
                "Set an LLM in config.toml (ollama_model_name, or another "
                "llm_provider), or turn off \"Match each picture to its "
                "narration line\" to fall back to a few topic keywords.",
            )
            return None
        aligned_per_line = bool(video_terms)
        logger.info(
            f"generated {len(video_terms)} per-line "
            f"{'image prompts' if wants_visual_prompt else 'search terms'} "
            f"for {len(narration_lines)} narration lines"
        )
    elif not video_terms:
        # 开启素材按文案顺序匹配后，关键词本身也必须按脚本叙事顺序生成；
        # 否则后续即使顺序下载和顺序拼接，也只能复用一组全局主题词，
        # 无法改善“后面内容的画面提前出现”的问题。
        video_terms = llm.generate_terms(
            video_subject=params.video_subject,
            video_script=utils.remove_pause_tags(video_script),
            amount=8 if params.match_materials_to_script else 5,
            match_script_order=params.match_materials_to_script,
            # Resolved from the same params the script used, so the two stages
            # cannot land on different providers.
            **_llm_override_kwargs(params),
        )
    else:
        if isinstance(video_terms, str):
            video_terms = [term.strip() for term in re.split(r"[,，]", video_terms)]
        elif isinstance(video_terms, list):
            video_terms = [term.strip() for term in video_terms]
        else:
            raise ValueError("video_terms must be a string or a list of strings.")

        # Delimiter-only input must not reach paid reranking or material search.
        video_terms = [term for term in video_terms if term]

        logger.debug(f"video terms: {utils.to_json(video_terms)}")

    if not video_terms:
        _mark_task_failed(
            task_id,
            "terms",
            "failed to generate video search terms",
        )
        return None

    # 可选的 TwelveLabs Marengo 语义重排：未启用时返回原顺序，无任何副作用。
    # 顺序匹配模式下关键词顺序本身就是脚本叙事顺序，必须保持原样，故跳过。
    # 逐句生成同样必须跳过：那组词是和旁白逐句对齐的，重排一次就全错位了，
    # 恰好会把这个功能要解决的问题重新制造出来。
    if getattr(params, "scene_plan", None):
        # 分镜里的提示词是一段对一段写好的：重排一次就全错位了。
        aligned_per_line = True
    if not params.match_materials_to_script and not aligned_per_line:
        video_terms = twelvelabs.rerank_terms_by_subject(
            video_subject=params.video_subject,
            search_terms=video_terms,
        )

    return video_terms


def save_script_data(task_id, video_script, video_terms, params):
    script_data = {
        "script": video_script,
        "search_terms": video_terms,
        "params": params,
    }
    task_artifacts.write_script_data(task_id, script_data)


def resolve_custom_audio_file(
    task_id: str,
    custom_audio_file: str | None,
    *,
    allow_server_file_input: bool = False,
) -> str:
    requested_file = (custom_audio_file or "").strip()
    if not requested_file:
        return ""

    task_dir = utils.task_dir(task_id)
    try:
        return file_security.resolve_path_within_directory(
            task_dir,
            requested_file,
        )
    except ValueError as exc:
        task_dir_error = exc

    # A missing path that otherwise stays inside the task directory is safe to
    # report precisely. Paths outside that boundary use the same generic error
    # regardless of whether they exist, so callers cannot probe the host filesystem.
    if str(task_dir_error) == "file does not exist":
        raise task_dir_error

    # HTTP requests and other untrusted callers must never turn a submitted path
    # into a server-side file read. WebUI uploads already live in the task directory;
    # only the local CLI explicitly opts into resolving files elsewhere on the host.
    if not allow_server_file_input:
        raise ValueError(
            "custom audio file must be stored within the current task directory"
        ) from task_dir_error

    server_audio_file = path.realpath(
        requested_file
        if path.isabs(requested_file)
        else path.join(utils.root_dir(), requested_file)
    )
    if not path.isabs(requested_file):
        project_root = path.realpath(utils.root_dir())
        try:
            if path.commonpath([project_root, server_audio_file]) != project_root:
                raise ValueError(
                    "relative custom audio paths must stay within the project directory"
                )
        except ValueError as exc:
            raise ValueError(
                "custom audio file must be task-local or an existing server-side file"
            ) from exc

    if not path.isfile(server_audio_file):
        raise ValueError(
            "custom audio file does not exist or is not a file"
        ) from task_dir_error

    return server_audio_file


def _resolve_reusable_voice_preview(
    task_id: str,
    params,
    video_script: str,
    voice_preview: dict | None,
) -> tuple[str, float, object] | None:
    """
    校验并解析 WebUI 提交的完整试听缓存。

    该载荷不是公开 API 参数，只能来自当前进程的 WebUI。即便如此，后台任务
    仍重新核对文案和全部配音参数，并限制音频位于当前任务目录；任何不一致都
    回退普通 TTS，不让过期试听污染正式成片。
    """
    if not voice_preview:
        return None

    expected_values = {
        "script": str(video_script or "").strip(),
        "voice_name": params.voice_name,
        "voice_rate": float(params.voice_rate),
        "voice_volume": float(params.voice_volume),
    }
    if not math.isclose(float(params.voice_volume), 1.0) or any(
        voice_preview.get(key) != value for key, value in expected_values.items()
    ):
        logger.info(
            f"skip stale voice preview cache, task_id: {task_id}, "
            "reason: voice parameters changed"
        )
        return None

    preview_file = path.realpath(str(voice_preview.get("audio_file") or ""))
    task_root = path.realpath(utils.task_dir(task_id))
    try:
        preview_is_task_local = path.commonpath([task_root, preview_file]) == task_root
    except ValueError:
        preview_is_task_local = False

    duration = voice_preview.get("duration")
    sub_maker = voice_preview.get("sub_maker")
    if (
        not preview_is_task_local
        or not path.isfile(preview_file)
        or not isinstance(duration, (int, float))
        or not math.isfinite(duration)
        or duration <= 0
        or sub_maker is None
    ):
        logger.warning(
            f"skip invalid voice preview cache, task_id: {task_id}, "
            f"audio_file: {preview_file or '<empty>'}"
        )
        return None

    logger.info(
        f"using full voice preview audio, task_id: {task_id}, duration: {duration:.2f}s"
    )
    return preview_file, math.ceil(duration), sub_maker


def generate_audio(
    task_id,
    params,
    video_script,
    voice_preview=None,
    *,
    allow_server_file_input: bool = False,
    voxcpm_reference_audio: bytes | None = None,
    voxcpm_prompt_audio: bytes | None = None,
    voxcpm_prompt_text: str = "",
):
    """
    Generate audio for the video script.
    If a custom audio file is provided, it will be used directly.
    There will be no subtitle maker object returned in this case.
    Otherwise, TTS will be used to generate the audio.
    Returns:
        - audio_file: path to the generated or provided audio file
        - audio_duration: duration of the audio in seconds
        - sub_maker: subtitle maker object if TTS is used, None otherwise
    """
    logger.info("\n\n## generating audio")
    # /audio 和 /subtitle 请求模型不包含 custom_audio_file，
    # 这里统一做兼容读取，避免直调接口时抛属性错误。
    requested_custom_audio_file = getattr(params, "custom_audio_file", None)
    try:
        custom_audio_file = resolve_custom_audio_file(
            task_id,
            requested_custom_audio_file,
            allow_server_file_input=allow_server_file_input,
        )
    except ValueError as exc:
        _mark_task_failed(
            task_id,
            "audio",
            f"invalid custom audio file: {exc}",
        )
        return None, None, None

    if not custom_audio_file and recording.mixed(getattr(params, "scene_plan", None)):
        return _narrate_around_recordings(
            task_id, params, video_script,
            voxcpm_reference_audio=voxcpm_reference_audio,
            voxcpm_prompt_audio=voxcpm_prompt_audio,
            voxcpm_prompt_text=voxcpm_prompt_text,
        )

    if not custom_audio_file:
        reusable_preview = _resolve_reusable_voice_preview(
            task_id,
            params,
            video_script,
            voice_preview,
        )
        if reusable_preview:
            return reusable_preview

        logger.info("no custom audio file provided, using TTS to generate audio.")
        audio_file = path.join(utils.task_dir(task_id), "audio.mp3")
        tts_kwargs = {
            "text": video_script,
            "voice_name": voice.parse_voice_name(params.voice_name),
            "voice_rate": params.voice_rate,
            "voice_file": audio_file,
        }
        if voxcpm_reference_audio is not None:
            tts_kwargs["voxcpm_reference_audio"] = voxcpm_reference_audio
        if voxcpm_prompt_audio is not None:
            tts_kwargs["voxcpm_prompt_audio"] = voxcpm_prompt_audio
            tts_kwargs["voxcpm_prompt_text"] = voxcpm_prompt_text
        sub_maker = voice.tts(**tts_kwargs)
        if sub_maker is None:
            _mark_task_failed(
                task_id,
                "audio",
                "failed to synthesize audio; verify the selected voice and TTS connectivity",
            )
            return None, None, None
        # Measure the real written audio_file, not sub_maker.cues[-1].end:
        # the latter is the last WORD BOUNDARY, and TTS leaves a fixed tail
        # past it (Edge TTS: ~0.88s at any length - 19% of a 7-word clip but
        # 1.4% of a 153-word one, so short scripts suffer most). The
        # under-count sizes paid generate_bgm() calls, is reported as
        # audio_duration to the API/WebUI, and under-sources
        # download_videos() material, scaled by video_count.
        file_duration = voice.get_audio_duration(audio_file)
        audio_duration = math.ceil(
            file_duration if file_duration > 0 else voice.get_audio_duration(sub_maker)
        )
        if audio_duration == 0:
            _mark_task_failed(task_id, "audio", "generated audio duration is zero")
            return None, None, None
        return audio_file, audio_duration, sub_maker
    else:
        logger.info(f"using custom audio file: {custom_audio_file}")
        audio_duration = voice.get_audio_duration(custom_audio_file)
        if audio_duration == 0:
            _mark_task_failed(
                task_id,
                "audio",
                "custom audio duration is zero",
            )
            return None, None, None
        return custom_audio_file, audio_duration, None


def _narrate_around_recordings(
    task_id, params, video_script, *, voxcpm_reference_audio=None,
    voxcpm_prompt_audio=None, voxcpm_prompt_text="",
):
    """The sound of a scene plan some of whose scenes play a recording taken
    from YouTube: the voice reads the rest, and the pieces are joined in the
    plan's order. Like a recording, it comes with no time for each line; the
    subtitle stage gets those by listening."""
    from app.services import scene_plan

    scenes = params.scene_plan
    same = lambda text: " ".join(str(text or "").split())  # noqa: E731
    if same(scene_plan.script_of({"scenes": scenes})) != same(video_script):
        _mark_task_failed(
            task_id, "audio",
            "the script no longer matches the scene plan, so there is no "
            "telling where its recordings go; send the plan again with the "
            "new narration",
        )
        return None, None, None

    def speak(text: str, file: str) -> bool:
        kwargs = {
            "text": text,
            "voice_name": voice.parse_voice_name(params.voice_name),
            "voice_rate": params.voice_rate,
            "voice_file": file,
        }
        if voxcpm_reference_audio is not None:
            kwargs["voxcpm_reference_audio"] = voxcpm_reference_audio
        if voxcpm_prompt_audio is not None:
            kwargs["voxcpm_prompt_audio"] = voxcpm_prompt_audio
            kwargs["voxcpm_prompt_text"] = voxcpm_prompt_text
        return voice.tts(**kwargs) is not None

    audio_file = path.join(utils.task_dir(task_id), "audio.mp3")
    try:
        recording.narrate_around(scenes, speak, utils.task_dir(task_id), audio_file)
    except recording.RecordingError as exc:
        _mark_task_failed(task_id, "audio", str(exc))
        return None, None, None
    audio_duration = math.ceil(voice.get_audio_duration(audio_file))
    if audio_duration == 0:
        _mark_task_failed(task_id, "audio", "generated audio duration is zero")
        return None, None, None
    return audio_file, audio_duration, None


def _time_script_against_recording(
    task_id, video_script, audio_file, final_subtitle_path,
) -> bool:
    """Time the script's lines against an uploaded recording by listening to
    it. Only with a speech model that is already on this machine: this is not
    the place to start a download nobody asked for."""
    if not subtitle.model_at_hand():
        logger.info(
            "the recording cannot be listened to (the whisper model is not on "
            "this machine), so the pictures will be spread evenly; set "
            "subtitle_provider = \"whisper\" to download it"
        )
        return False
    try:
        with staged_subtitle_file(final_subtitle_path) as subtitle_path:
            if not recording.time_the_script(
                video_script, audio_file, utils.task_dir(task_id), subtitle_path
            ):
                return False
            os.replace(subtitle_path, final_subtitle_path)
        return True
    except Exception as exc:
        logger.warning(f"the script could not be timed against the recording: {exc}")
        return False


def generate_subtitle(task_id, params, video_script, sub_maker, audio_file):
    """
    Generate the subtitle file for the video script.

    The file serves two purposes: captions burned into the picture, which
    ``subtitle_enabled`` controls, and the per-line timing that the pictures
    are aligned against, which is needed either way. So it is written even
    when captions are switched off - but then only from the timings the TTS
    already returned, never by loading whisper.

    Returns the path, or "" when no timings are available at all.
    """
    logger.info("\n\n## generating subtitle")

    # 字幕文件有两个用途，而这里原来只认一个。
    #
    # 看得见的那个是烧进画面的字幕，由 ``subtitle_enabled`` 控制。看不见的那个
    # 是**画面对齐旁白的唯一时间来源**：``scene_manifest.narration_segments``
    # 读的就是这个文件，读不到就返回空列表，于是 ``plan_windows`` 退回按比例
    # 平均铺——每张图一样长，不管它那句话念了多久。
    #
    # 所以"不显示字幕"不该把时间轴一起关掉。实测一位用户的
    # subtitle_enabled = false，于是逐句同步一次都没有生效过，而两边都不知道
    # ——界面上没有任何地方会说"这条片子没有时间轴，画面是平均铺的"。
    #
    # 但只要时间轴的时候绝不能为它去下载 whisper 模型：那是几 GB 的下载，而
    # 用户要的只是别显示字幕。所以这条路只用 TTS 顺手给出的时间轴；拿不到就
    # 如实说一句，然后维持原来的行为。
    #
    # The subtitle file is also the only source of per-line timing, so turning
    # captions off used to turn the picture sync off with it, silently. This
    # keeps writing the file for timing, and never reaches for whisper to do
    # it, because that would be a multi-gigabyte download for someone who only
    # asked not to see captions.
    wants_captions = bool(params.subtitle_enabled)
    timing_only = not wants_captions

    final_subtitle_path = path.join(utils.task_dir(task_id), "subtitle.srt")
    subtitle_provider = config.app.get("subtitle_provider", "edge").strip().lower()
    if (
        sub_maker is None
        and subtitle_provider != "whisper"
        and (str(getattr(params, "custom_audio_file", "") or "").strip()
             or recording.mixed(getattr(params, "scene_plan", None)))
        and _time_script_against_recording(
            task_id, video_script, audio_file, final_subtitle_path)
    ):
        # A recording has no voice to hand back the time of each line, so the
        # script is timed by listening to it. Without this the pictures of a
        # video made over a recording are spread evenly, whatever is said.
        return final_subtitle_path
    if (
        voice.times_estimated(sub_maker)
        and subtitle_provider != "whisper"
        and getattr(params, "subtitle_display_mode", "sentence") != "word_by_word"
        and _time_script_against_recording(
            task_id, video_script, audio_file, final_subtitle_path)
    ):
        # The voice service gave no times, only the audio, so each line's
        # time was a guess from its length, and the guess drifts: a line
        # selected on the timeline played the next one. Listened to instead,
        # with the speech model only if it is already here.
        logger.info("the voice gave no line times, so they were taken by "
                    "listening to the narration")
        return final_subtitle_path
    if timing_only:
        if sub_maker is None:
            logger.info(
                "subtitles are off and the voice returned no timings, so the "
                "pictures will be spread evenly rather than following each "
                "narration line"
            )
            return ""
        # 不碰 whisper——见上。
        subtitle_provider = "edge"
        logger.info(
            "subtitles are off, writing the cue file for picture timing only"
        )
    logger.info(f"\n\n## generating subtitle, provider: {subtitle_provider}")

    if not subtitle_provider:
        logger.info("subtitle provider is empty, skip subtitle generation")
        return ""

    if sub_maker is None and subtitle_provider != "whisper":
        # 自定义音频不会经过 TTS，因此没有 Edge/Azure 等 TTS 返回的
        # sub_maker 时间轴。只有 Whisper 可以直接从音频文件转写字幕；
        # 其他字幕提供方继续保持原有行为，避免生成错误的空时间轴。
        logger.warning(
            "subtitle maker is missing, skip subtitle generation for provider: "
            f"{subtitle_provider}"
        )
        return ""

    is_word_level = getattr(params, "subtitle_display_mode", "sentence") == "word_by_word"

    # A failed retry must never reuse captions from an earlier narration.
    with staged_subtitle_file(final_subtitle_path) as subtitle_path:
        if subtitle_provider == "edge":
            voice.create_subtitle(
                text=video_script,
                sub_maker=sub_maker,
                subtitle_file=subtitle_path,
                word_level=is_word_level,
            )
            if not os.path.exists(subtitle_path):
                # Edge 字幕偶尔会因为时间轴与文案无法匹配而没有产出文件。这里不能
                # 自动切换到 Whisper，否则首次失败会在用户不知情的情况下下载数 GB
                # 的模型。只有显式配置 Whisper 时才允许加载模型，Edge 失败则保留
                # 无字幕视频并记录原因，避免意外的网络和磁盘开销。
                logger.warning(
                    "edge subtitle generation did not produce a subtitle file; "
                    "skip subtitles without falling back to whisper"
                )
                return ""

        if subtitle_provider == "whisper":
            subtitle.create(
                audio_file=audio_file,
                subtitle_file=subtitle_path,
                word_level=is_word_level,
            )
            if not subtitle.file_to_subtitles(subtitle_path):
                logger.warning("whisper produced no usable subtitle cues")
                return ""
            if not is_word_level:
                logger.info("\n\n## correcting subtitle")
                subtitle.correct(subtitle_file=subtitle_path, video_script=video_script)

        subtitle_lines = subtitle.file_to_subtitles(subtitle_path)
        if not subtitle_lines:
            logger.warning(f"subtitle file is invalid: {subtitle_path}")
            return ""

        os.replace(subtitle_path, final_subtitle_path)
        return final_subtitle_path


def get_video_materials(
    task_id,
    params,
    video_terms,
    audio_duration,
    loomloom_video_request: loomloom.LoomLoomConfirmedVideoRequest | None = None,
    jalapeno_video_endpoint: volcengine_seedance.SeedanceEndpoint | None = None,
    codex_image_context: codex_image.CodexImageContext | None = None,
):
    if params.video_source == "local":
        logger.info("\n\n## preprocess local materials")
        materials = video.preprocess_video(
            materials=params.video_materials,
            clip_duration=params.video_clip_duration,
            image_motion=params.image_motion,
        )
        if not materials:
            _mark_task_failed(
                task_id,
                "materials",
                "no valid local video materials were found",
            )
            return None
        return [material_info.url for material_info in materials]
    elif params.video_source == "loomloom":
        if not isinstance(
            loomloom_video_request, loomloom.LoomLoomConfirmedVideoRequest
        ):
            _mark_task_failed(
                task_id,
                "materials",
                "LoomLoom video generation requires a confirmed quote",
            )
            return None

        request = loomloom_video_request
        logger.info(
            "\n\n## generating "
            f"{len(request.batch.input_rows)} video materials with LoomLoom"
        )
        run_id = ""
        try:
            request.validate()
            backend = loomloom.LoomLoomVideoBackend(request.settings)
            generation_progress.submitting("loomloom")
            execution = backend.execute(
                request.batch,
                client_request_id=request.client_request_id,
                listing_version_id=request.listing_version_id,
                confirm=True,
            )
            run_id = execution.run_id
            # execute 返回即表示付费任务已经由远端接受。必须先把 run ID 写入
            # 进程日志，即使 Redis 等状态后端随后不可用，运维人员仍能凭日志
            # 在胜算云侧定位任务，不能让唯一标识只存在于局部变量中。
            logger.info(
                "LoomLoom paid video run created: "
                f"task_id={task_id}, run_id={run_id}, "
                f"listing_version_id={request.listing_version_id}"
            )
            # 付费任务一旦创建就立即记录远端 ID。即使后续轮询超时，日志和任务
            # 状态仍能帮助用户或平台支持人员定位并找回已经生成的产物。状态后端
            # 故障只能降低可观测性，不能中断已经开始计费的远端任务和产物下载。
            _record_loomloom_run_reference(
                task_id=task_id,
                run_id=run_id,
                listing_version_id=request.listing_version_id,
            )
            backend.wait_for_run(run_id)
            return list(
                backend.download_video_results(
                    run_id,
                    utils.task_dir(task_id),
                )
            )
        except (loomloom.LoomLoomError, ValueError) as exc:
            _mark_task_failed(
                task_id,
                "materials",
                str(exc),
                details={
                    "loomloom_run_id": run_id,
                    "loomloom_listing_version_id": request.listing_version_id,
                },
            )
            return None
    else:
        logger.info(f"\n\n## downloading videos from {params.video_source}")
        generation_options = (
            {"jalapeno_video_endpoint": jalapeno_video_endpoint}
            if params.video_source == "jalapeno" and jalapeno_video_endpoint is not None
            else {}
        )
        if params.video_source == "codex_image":
            generation_options["codex_image_context"] = codex_image_context
        # 顺序匹配模式只在用户显式开启时生效。这里强制素材下载按关键词顺序
        # 轮询，避免某个早期关键词下载太多素材，把后续脚本主题挤出最终时间线。
        # 逐句生成的关键词本身就是按旁白顺序排的，取材和拼接必须保持这个
        # 顺序，否则第 i 句配的画面又会跑到别处去——那正是这个功能要修的问题。
        keep_script_order = bool(params.match_materials_to_script) or bool(
            getattr(params, "align_terms_to_narration", False)
        )
        try:
            # The model this video is drawn with (``pin_image_model``).
            with material.drawing_with(getattr(params, "image_model", "")):
                downloaded_videos = material.download_videos(
                    task_id=task_id,
                    search_terms=video_terms,
                    source=params.video_source,
                    video_aspect=params.video_aspect,
                    video_concat_mode=(
                        VideoConcatMode.sequential
                        if keep_script_order
                        else params.video_concat_mode
                    ),
                    audio_duration=audio_duration * params.video_count,
                    max_clip_duration=params.video_clip_duration,
                    match_script_order=keep_script_order,
                    image_motion=params.image_motion,
                    # 出片用的画风。和下面重生成读的是同一个值，两者不会分叉。
                    image_prompt_template=resolve_image_prompt_template(params),
                    # 这是"把这条任务铺满旁白"的那一趟,所以上一趟半路断掉时已经
                    # 买下并渲好的画面接着用。新任务的目录是空的,这个开关对它没有
                    # 任何影响;真正用到它的是从素材阶段恢复的那条路。
                    # 编辑器里重生成单张图走的是同一个下载函数但不开这个开关——
                    # 那里要的是照新提示词重画,不是把旧图找回来。
                    continue_unfinished=True,
                    # 素材阶段占用 40%~50%：每下完一个文件推进一次，慢速网络下
                    # 进度条不再长时间停在 40%。
                    progress_callback=_stage_progress_reporter(task_id, 40, 50),
                    **generation_options,
                )
        except volcengine_seedance.VolcEngineSeedanceError as exc:
            # 未确认状态和已生成但下载失败都对应一个可在方舟控制台恢复的远端
            # 任务。统一从异常携带的 task_id 写入失败状态，避免不同异常分支
            # 各自维护恢复信息并在后续扩展时再次遗漏。
            remote_task_id = str(getattr(exc, "task_id", "") or "").strip()
            details = (
                {("jalapeno_task_id" if params.video_source == "jalapeno"
                  else "volcengine_seedance_task_id"): remote_task_id}
                if remote_task_id
                else None
            )
            _mark_task_failed(
                task_id,
                "materials",
                str(exc),
                details=details,
            )
            return None
        except (
            material.WaveSpeedUnconfirmedTaskError,
            material.WaveSpeedDownloadError,
        ) as exc:
            # Once a paid prediction exists, a polling or download failure must
            # leave its ID in task state. Earlier successful clips cannot turn
            # this incomplete run into an apparently completed video task.
            prediction_id = str(getattr(exc, "prediction_id", "") or "").strip()
            details = {"wavespeed_prediction_id": prediction_id} if prediction_id else None
            _mark_task_failed(task_id, "materials", str(exc), details=details)
            return None
        except material.OpenAIImagePaidResultError as exc:
            # A paid request with an uncertain response, failed result download,
            # or failed local render must stop before another image order.
            details = (
                {"error_key": exc.key, "error_params": exc.params}
                if isinstance(exc, material.CodexImageMaterialError)
                else None
            )
            _mark_task_failed(task_id, "materials", str(exc), details=details)
            return None
        except ofox.OFoxError as exc:
            # 与方舟同一恢复语义：未确认状态和已生成但下载失败都对应一个可在
            # OFox 控制台恢复的远端任务，统一从异常携带的 task_id 写入失败状态。
            remote_task_id = str(getattr(exc, "task_id", "") or "").strip()
            details = (
                {"ofox_task_id": remote_task_id} if remote_task_id else None
            )
            _mark_task_failed(
                task_id,
                "materials",
                str(exc),
                details=details,
            )
            return None
        except metaso_minimax.MetasoMiniMaxError as exc:
            # 秘塔任务与方舟任务使用不同的恢复入口和字段名，不能合并成一个
            # 模糊的 remote_task_id。保留明确 Provider 前缀便于 API、WebUI
            # 和运维日志直接定位对应平台。
            remote_task_id = str(getattr(exc, "task_id", "") or "").strip()
            details = (
                {"metaso_minimax_task_id": remote_task_id} if remote_task_id else None
            )
            _mark_task_failed(
                task_id,
                "materials",
                str(exc),
                details=details,
            )
            return None
        except infistar_video.InfistarVideoError as exc:
            remote_task_id = str(exc.task_id or "").strip()
            _mark_task_failed(
                task_id, "materials", str(exc),
                details={"infistar_task_id": remote_task_id} if remote_task_id else None,
            )
            return None
        except muapi.MuAPIError as exc:
            # MuAPI tasks are billable after acceptance.  Preserve the remote
            # request ID on any ambiguous or post-completion failure so the
            # user can recover it from the provider dashboard.
            remote_task_id = str(getattr(exc, "task_id", "") or "").strip()
            details = {"muapi_task_id": remote_task_id} if remote_task_id else None
            _mark_task_failed(
                task_id,
                "materials",
                str(exc),
                details=details,
            )
            return None
        if not downloaded_videos:
            _mark_task_failed(
                task_id,
                "materials",
                f"failed to download video materials from {params.video_source}",
            )
            return None
        return downloaded_videos


def _record_loomloom_run_reference(
    *, task_id: str, run_id: str, listing_version_id: str
) -> bool | None:
    """
    尽最大努力保存已创建的付费 LoomLoom Run，不让状态故障中断远端任务。

    返回 True 表示保存成功，False 表示任务记录已经不存在，None 表示状态后端
    在有限重试后仍不可用。调用方无论得到哪种结果都应继续轮询和下载，因为
    execute 已经产生外部付费副作用，停止本地流程只会让产物更难找回。
    """
    fields = {
        "loomloom_run_id": run_id,
        "loomloom_listing_version_id": listing_version_id,
    }
    for attempt in range(1, _LOOMLOOM_STATE_WRITE_ATTEMPTS + 1):
        try:
            updated = sm.state.patch_task(task_id, **fields)
        except Exception as exc:
            if attempt >= _LOOMLOOM_STATE_WRITE_ATTEMPTS:
                logger.exception(
                    "failed to persist LoomLoom paid run after retries: "
                    f"task_id={task_id}, run_id={run_id}, attempts={attempt}, "
                    f"error={exc}"
                )
                return None
            logger.warning(
                "retry LoomLoom paid run state update: "
                f"task_id={task_id}, run_id={run_id}, attempt={attempt}, "
                f"error={exc}"
            )
            time.sleep(_LOOMLOOM_STATE_RETRY_DELAY_SECONDS)
            continue

        if updated is False:
            logger.warning(
                "could not persist LoomLoom paid run because task is missing: "
                f"task_id={task_id}, run_id={run_id}"
            )
        return updated

    return None


def _get_material_source_groups(task_id: str, video_paths: list[str]) -> dict[str, str]:
    """Recover keyword groups from the downloaded material manifest."""
    try:
        with open(path.join(utils.task_dir(task_id), "script.json"), encoding="utf-8") as file:
            payload = json.load(file)
        groups = {
            record["local_file"]: record["search_term"]
            for record in payload.get("material_sources", [])
            if isinstance(record, dict)
            and isinstance(record.get("local_file"), str)
            and isinstance(record.get("search_term"), str)
            and record["search_term"]
        }
        return {
            file: groups[path.basename(file)]
            for file in video_paths
            if path.basename(file) in groups
        }
    except (OSError, ValueError, AttributeError, TypeError) as exc:
        logger.warning(f"Cannot read material keyword groups: task_id={task_id}, error={exc}")
        return {}


def generate_final_videos(
    task_id, params, downloaded_videos, audio_file, subtitle_path, audio_duration,
    *, partial_results: dict | None = None, edit_list: list[dict] | None = None,
):
    """Record completed outputs even if a later clip raises before returning.

    ``edit_list`` 是时间线编辑的可选剪辑表；为空时拼接逻辑与本功能上线前
    完全一致。参数带默认值，既有调用方和测试都不需要改。
    """
    final_video_paths = []
    combined_video_paths = []
    warnings = []
    if partial_results is not None:
        # The caller owns this snapshot so it can report completed files even
        # when the state backend fails during a progress/checkpoint write.
        partial_results.update(
            videos=final_video_paths, combined_videos=combined_video_paths,
            warnings=warnings,
        )
    allocate_batch_materials = params.video_count > 1 and params.video_source in {
        "pexels", "pixabay", "coverr", "local"
    }
    source_usage = {}
    material_selections = []
    source_groups = (
        _get_material_source_groups(task_id, downloaded_videos)
        if (allocate_batch_materials and params.match_materials_to_script
            and params.video_source != "local")
        else {}
    )
    video_music_provider = _VIDEO_MUSIC_PROVIDERS.get(params.bgm_type)
    video_music_requested = (
        video_music_provider is not None
        and bgm_service.should_use_bgm(params.bgm_type, params.bgm_volume)
    )
    # Matching preserves keyword order; batch allocation varies each keyword's candidates.
    if params.match_materials_to_script:
        video_concat_mode = VideoConcatMode.sequential
    elif params.video_count == 1:
        video_concat_mode = params.video_concat_mode
    else:
        video_concat_mode = VideoConcatMode.random
    video_transition_mode = params.video_transition_mode

    _progress = 50
    for i in range(params.video_count):
        index = i + 1
        if partial_results is not None:
            partial_results["failed_video_index"] = index
        combined_video_path = path.join(
            utils.task_dir(task_id), f"combined-{index}.mp4"
        )
        logger.info(f"\n\n## combining video: {index} => {combined_video_path}")
        used_video_paths = []
        # 每两段画面的交界时刻。转场音效要响在点上,而"点在哪里"只有切片那一层
        # 知道——合成之后就只剩一条拼好的 MP4 了。没选音效时这个列表照样会填,
        # 但不会有人读它。
        clip_boundaries: list[float] = []
        # 每一刀响哪一声，与 clip_boundaries 一一对应。空字符串是"跟整条片子
        # 一样"，"none" 是这一刀不要响。每段自己挑的音效只有切片那一层知道是
        # 哪一段切到哪一段。
        clip_cut_sounds: list[str] = []
        batch_options = (
            {
                "source_usage": source_usage,
                "source_groups": source_groups,
                "used_video_paths": used_video_paths,
            }
            if allocate_batch_materials else {}
        )
        # 每条视频占 50% 进度中的一份，合成与最终编码各占一半。片段处理是
        # 合成里最耗时的部分，逐段推进这一半的进度。
        combine_share = 50 / params.video_count / 2
        video.combine_videos(
            combined_video_path=combined_video_path,
            video_paths=downloaded_videos,
            audio_file=audio_file,
            video_aspect=params.video_aspect,
            video_fit_mode=params.video_fit_mode,
            video_concat_mode=video_concat_mode,
            video_transition_mode=video_transition_mode,
            max_clip_duration=params.video_clip_duration,
            threads=params.n_threads,
            clip_speed=params.video_clip_speed,
            progress_callback=_stage_progress_reporter(
                task_id, _progress, _progress + combine_share
            ),
            # 空列表时 combine_videos 走原来那条路，行为与本功能上线前一致。
            edit_list=edit_list or None,
            clip_boundaries=clip_boundaries,
            clip_cut_sounds=clip_cut_sounds,
            **batch_options,
        )
        if allocate_batch_materials:
            selected_sources = list(dict.fromkeys(used_video_paths))
            reused_sources = [file for file in selected_sources if source_usage.get(file, 0)]
            for file in selected_sources:
                source_usage[file] = source_usage.get(file, 0) + 1
            material_selections.append({
                "video_index": index,
                "local_files": [path.basename(file) for file in used_video_paths],
                "reused_files": [path.basename(file) for file in reused_sources],
            })
            task_artifacts.patch_script_data(task_id, material_selections=material_selections)
            logger.info(
                f"Batch material allocation: video_index={index}, "
                f"sources={len(selected_sources)}, reused_sources={len(reused_sources)}"
            )
            if reused_sources:
                warnings.append({
                    "code": "batch_materials_reused",
                    "video_index": index,
                    "count": len(reused_sources),
                })

        _progress += 50 / params.video_count / 2
        sm.state.update_task(task_id, progress=_progress)

        final_video_path = path.join(utils.task_dir(task_id), f"final-{index}.mp4")

        # 视频配乐模式先明确禁用默认 BGM 解析，避免旧任务残留的 bgm_file 被
        # 误用。只有音量大于 0 才生成代理并调用付费 API；0 音量统一跳过。
        bgm_file_override = "" if video_music_provider else None
        if video_music_requested:
            service = video_music_provider["service"]
            display_name = video_music_provider["display_name"]
            warning_code = video_music_provider["warning_code"]
            generated_bgm_path = path.join(
                utils.task_dir(task_id),
                (f"{params.bgm_type}-bgm-{index}{video_music_provider['suffix']}"),
            )
            try:
                service.generate_bgm(
                    video_path=combined_video_path,
                    output_path=generated_bgm_path,
                    video_duration=audio_duration,
                    prompt=_get_video_music_prompt(params),
                )
                bgm_file_override = generated_bgm_path
            except video_music_provider["error_type"] as exc:
                # 视频、旁白和字幕都已生成时，第三方配乐临时失败不应浪费整条
                # 任务。当前视频明确禁用 BGM，并把降级结果返回 WebUI 提醒用户。
                logger.warning(
                    f"{display_name} BGM generation failed: task_id={task_id}, "
                    f"video_index={index}, error={exc}"
                )
                bgm_file_override = ""
                warnings.append({"code": warning_code, "video_index": index})

        logger.info(f"\n\n## generating video: {index} => {final_video_path}")
        # ``finish_look`` 不为空的任务由 ffmpeg 那一遍精修出成片；为空时照旧。
        # 两个函数的参数和返回值是同一套约定。
        render_final = (
            finishing.render if finishing.wanted(params) else video.generate_video
        )
        bgm_mix_succeeded = render_final(
            video_path=combined_video_path,
            audio_path=audio_file,
            subtitle_path=subtitle_path,
            output_file=final_video_path,
            params=params,
            bgm_file_override=bgm_file_override,
            transition_sound_times=clip_boundaries,
            transition_sound_names=clip_cut_sounds,
        )
        if (
            video_music_provider is not None
            and bgm_file_override
            and not bgm_mix_succeeded
        ):
            # 第三方已成功返回并通过 FFmpeg 校验，但 MoviePy 最终混音仍可能
            # 因运行环境失败。视频服务会保留无 BGM 成片；API 生成失败时
            # override 为空，因此不会重复追加警告。
            warnings.append(
                {
                    "code": video_music_provider["warning_code"],
                    "video_index": index,
                }
            )

        # A video of the user's own, played inside the finished file (``media_clip``).
        # After either renderer, so neither grades it, subtitles it or puts
        # music under it. Imported here: it imports the scene editor.
        from app.services import media_clip

        media_clip.insert_for_task(
            task_id, final_video_path, params, made_cuts=clip_boundaries)

        final_video_paths.append(final_video_path)
        combined_video_paths.append(combined_video_path)
        _progress += 50 / params.video_count / 2
        sm.state.update_task(
            task_id, progress=_progress, videos=list(final_video_paths),
            combined_videos=list(combined_video_paths), warnings=list(warnings) or None,
        )

    return final_video_paths, combined_video_paths, warnings


def _patch_cross_post_state(task_id: str, **kwargs) -> bool | None:
    """安全更新发布字段；短暂状态后端故障时有限重试。"""
    for attempt in range(1, _CROSS_POST_STATE_WRITE_ATTEMPTS + 1):
        try:
            return sm.state.patch_task(task_id, **kwargs)
        except Exception as exc:
            # Redis 短暂断连不应让任务永久停留在 pending/processing。发布状态
            # 写入频率很低，这里使用固定次数和短等待即可覆盖瞬时故障，同时
            # 避免后台线程无限阻塞。最后一次失败保留完整堆栈便于定位。
            if attempt >= _CROSS_POST_STATE_WRITE_ATTEMPTS:
                logger.exception(
                    f"failed to update cross-post state after retries, "
                    f"task_id: {task_id}, fields: {', '.join(kwargs)}, "
                    f"attempts: {attempt}, error: {exc}"
                )
                return None

            logger.warning(
                f"retry cross-post state update, task_id: {task_id}, "
                f"fields: {', '.join(kwargs)}, attempt: {attempt}, error: {exc}"
            )
            time.sleep(_CROSS_POST_STATE_RETRY_DELAY_SECONDS)

    return None


def _record_cross_post_failure(
    task_id: str,
    error: Exception,
    results: list[dict] | None = None,
) -> None:
    """尽最大努力保存发布失败；状态后端不可用时由日志保留诊断信息。"""
    updated = _patch_cross_post_state(
        task_id,
        cross_post_state=const.CROSS_POST_STATE_FAILED,
        cross_post_results=results or None,
        cross_post_error=str(error),
        cross_post_owner=None,
    )
    if updated is False:
        logger.warning(f"discard cross-post failure for missing task: {task_id}")


def _ensure_cross_post_terminal_state(task_id: str) -> None:
    """Future 结束后把仍处于活动态的任务收敛为失败。"""
    try:
        task = sm.state.get_task(task_id)
    except Exception as exc:
        # 此处已经是 Future 的最终回调，没有后续同步调用方可以处理异常。
        # 状态后端恢复后，下一次进程启动仍会通过恢复逻辑处理遗留状态。
        logger.exception(
            f"failed to verify final cross-post state, task_id: {task_id}, error: {exc}"
        )
        return

    if not task or task.get("cross_post_state") not in _ACTIVE_CROSS_POST_STATES:
        return

    logger.warning(
        f"cross-post worker ended without terminal state, task_id: {task_id}, "
        f"state: {task.get('cross_post_state')}"
    )
    _record_cross_post_failure(
        task_id,
        RuntimeError("cross-post worker ended without persisting a terminal state"),
        task.get("cross_post_results"),
    )


def recover_interrupted_cross_posts(page_size: int = 100) -> int | None:
    """
    将进程重启后无法恢复的发布任务标记为失败。

    跨平台发布使用当前进程内的线程池，不是持久化任务队列。进程启动时，
    Redis 中残留的 pending/processing 不会自动继续执行；如果继续把它们视为
    运行中，用户将永久无法删除任务。这里仅收集一次任务 ID，再读取当前状态；
    不能跨多次 Redis SCAN 按页码推进，否则扫描顺序变化会漏掉遗留任务。
    只处理当前进程没有对应 Future 的活动记录，并保留已经生成的视频结果。
    """
    recovered = 0
    try:
        task_ids = sm.state.list_task_ids(scan_count=page_size)
        for task_id in task_ids:
            # 扫描之后任务可能已被删除或转为终态；以最新状态决定是否恢复，
            # 不能使用扫描时的旧快照覆盖已经完成的发布结果。
            task = sm.state.get_task(task_id)
            if (
                not task
                or task.get("cross_post_state") not in _ACTIVE_CROSS_POST_STATES
                or _is_cross_post_active_in_process(task_id)
                or _is_cross_post_owner_alive(task.get("cross_post_owner"))
            ):
                continue

            updated = _patch_cross_post_state(
                task_id,
                cross_post_state=const.CROSS_POST_STATE_FAILED,
                cross_post_error=_INTERRUPTED_CROSS_POST_ERROR,
                cross_post_owner=None,
            )
            if updated is True:
                recovered += 1
    except Exception as exc:
        logger.exception(f"failed to recover interrupted cross-post tasks: {exc}")
        return None

    if recovered:
        logger.warning(f"recovered interrupted cross-post tasks: {recovered}")
    return recovered


def _run_cross_post(
    task_id: str,
    video_paths: tuple[str, ...],
    video_subject: str,
    video_script: str,
    video_language: str,
    platforms: tuple[str, ...],
    youtube_privacy_status: str,
    youtube_made_for_kids: bool = False,
    upload_account: dict | None = None,
) -> None:
    """后台执行跨平台发布，并只补充发布相关的任务字段。"""
    results = []
    try:
        state_updated = _patch_cross_post_state(
            task_id,
            cross_post_state=const.CROSS_POST_STATE_PROCESSING,
            cross_post_error=None,
            cross_post_owner=_cross_post_process_owner,
        )
        if state_updated is not True:
            # False 表示任务已删除，None 表示状态后端暂时不可用。两种情况都
            # 不应继续调用第三方接口，否则用户无法查询或控制这次发布。
            if state_updated is False:
                logger.warning(f"skip cross-post for missing task: {task_id}")
            else:
                _record_cross_post_failure(
                    task_id,
                    RuntimeError("failed to persist cross-post processing state"),
                )
            return

        logger.info(
            f"cross-post started, task_id: {task_id}, platforms: {', '.join(platforms)}"
        )
        youtube_extra = None
        post_title = video_subject or "Check out this video! #shorts #viral"
        if platforms:
            has_youtube = any(platform.startswith("youtube") for platform in platforms)
            social_platform = "youtube_shorts"
            if not has_youtube:
                first = (platforms[0] or "").strip().lower()
                # llm.py resolves unknown ids to its default platform.
                social_platform = _CROSS_POST_SOCIAL_PLATFORMS.get(first, first)
            metadata = llm.generate_social_metadata(
                video_subject=video_subject,
                video_script=video_script,
                language=video_language or "",
                platform=social_platform,
            )
            if has_youtube:
                youtube_extra = {
                    "youtube_title": metadata.get("title", video_subject),
                    "youtube_description": metadata.get("caption", ""),
                    "tags": metadata.get("hashtags", []),
                    "privacyStatus": youtube_privacy_status,
                    "selfDeclaredMadeForKids": youtube_made_for_kids,
                    "containsSyntheticMedia": True,
                }
            post_title = (
                metadata.get("caption")
                or metadata.get("title")
                or video_subject
                or "Check out this video! #shorts #viral"
            )

        for video_path in video_paths:
            pending_result_index = None

            def record_background_request(request_id: str) -> None:
                nonlocal pending_result_index
                # Persist the remote handle before polling. If this process
                # exits mid-upload, recovery can expose the ID to the user.
                pending_result_index = len(results)
                results.append(
                    {
                        "video_index": pending_result_index + 1,
                        "request_id": request_id,
                        "status": "processing",
                    }
                )
                if _patch_cross_post_state(
                    task_id, cross_post_results=list(results)
                ) is not True:
                    logger.warning(
                        "could not persist background upload request ID: "
                        f"task_id={task_id}, request_id={request_id}"
                    )

            upload_kwargs = {}
            if upload_account is not None:
                upload_kwargs["account"] = upload_account
            result = upload_post.cross_post_video(
                video_path=video_path,
                title=post_title,
                platforms=list(platforms),
                youtube_extra=youtube_extra,
                on_background_start=record_background_request,
                **upload_kwargs,
            )
            if not isinstance(result, dict):
                result = {
                    "success": False,
                    "error": "Upload-Post returned an invalid response",
                }
            if pending_result_index is None:
                results.append(result)
            else:
                results[pending_result_index] = result

        failures = [result for result in results if not result.get("success")]
        if failures:
            error_messages = [
                str(
                    result.get("error")
                    or result.get("message")
                    or "unknown upload error"
                )
                for result in failures
            ]
            cross_post_state = const.CROSS_POST_STATE_FAILED
            cross_post_error = "; ".join(error_messages)
            logger.warning(
                f"cross-post completed with failures, task_id: {task_id}, "
                f"failed: {len(failures)}, total: {len(results)}"
            )
        else:
            cross_post_state = const.CROSS_POST_STATE_COMPLETE
            cross_post_error = None
            logger.success(
                f"cross-post completed, task_id: {task_id}, videos: {len(results)}"
            )

        state_updated = _patch_cross_post_state(
            task_id,
            cross_post_state=cross_post_state,
            cross_post_results=results,
            cross_post_error=cross_post_error,
            cross_post_owner=None,
        )
        if state_updated is False:
            logger.warning(f"discard cross-post result for missing task: {task_id}")
        elif state_updated is None:
            # 上传已经结束但结果没有持久化时，不能继续保留 processing。
            # 失败状态写入会再次经过有限重试，至少让调用方得到明确终态。
            _record_cross_post_failure(
                task_id,
                RuntimeError("failed to persist final cross-post result"),
                results,
            )
    except Exception as exc:
        # 发布失败只影响发布状态，不能反向覆盖已经完成的视频任务。
        # 异常原文写入任务状态，API 调用方无需访问服务端日志也能定位问题。
        logger.exception(f"cross-post failed, task_id: {task_id}, error: {exc}")
        _record_cross_post_failure(task_id, exc, results)


def _run_cross_post_with_slot(*args) -> None:
    """执行发布任务，并确保成功、失败或异常时都会归还队列容量。"""
    try:
        _run_cross_post(*args)
    except Exception as exc:
        # _run_cross_post 已处理预期异常；这里是最后一道保护，避免未来新增
        # 逻辑抛出的异常只保存在无人读取的 Future 中。
        task_id = str(args[0]) if args else "unknown"
        logger.exception(f"cross-post worker crashed, task_id: {task_id}, error: {exc}")
        if args:
            _record_cross_post_failure(task_id, exc)
    finally:
        _cross_post_slots.release()


def _finalize_cross_post_future(task_id: str, future: Future) -> None:
    """清理 Future 注册，并确保取消、异常和状态写入失败都能收敛。"""
    _unregister_cross_post_future(task_id, future)

    try:
        error = future.exception()
    except CancelledError:
        logger.warning(f"cross-post future was cancelled, task_id: {task_id}")
        # Future 在开始执行前被取消时，worker 的 finally 不会运行，因此需要
        # 在回调中归还队列容量，并把持久化状态改为失败。
        _cross_post_slots.release()
        _record_cross_post_failure(
            task_id,
            RuntimeError("cross-post job was cancelled before execution"),
        )
        return
    except Exception as exc:
        logger.exception(
            f"failed to inspect cross-post future, task_id: {task_id}, error: {exc}"
        )
        _ensure_cross_post_terminal_state(task_id)
        return

    if error is not None:
        logger.error(
            f"cross-post future failed, task_id: {task_id}, "
            f"error: {type(error).__name__}: {error}"
        )

    _ensure_cross_post_terminal_state(task_id)


def _schedule_cross_post(
    task_id: str,
    video_paths: list[str],
    params: VideoParams,
    video_script: str,
    platforms: list[str],
    youtube_privacy_status: str,
    youtube_made_for_kids: bool = False,
) -> str | None:
    """提交后台发布任务；成功返回 None，调度失败返回可查询的错误原因。"""
    if not _cross_post_slots.acquire(blocking=False):
        error = "cross-post queue is full; publishing was skipped"
        logger.warning(
            f"skip cross-post because queue is full, task_id: {task_id}, "
            f"capacity: {_cross_post_max_pending_tasks}"
        )
        _patch_cross_post_state(
            task_id,
            cross_post_state=const.CROSS_POST_STATE_FAILED,
            cross_post_error=error,
            cross_post_owner=None,
        )
        return error

    try:
        future = _cross_post_executor.submit(
            _run_cross_post_with_slot,
            task_id,
            tuple(video_paths),
            params.video_subject or "",
            video_script,
            params.video_language or "",
            tuple(platforms),
            youtube_privacy_status,
            youtube_made_for_kids,
            upload_post.upload_post_service.snapshot_account(),
        )
        _register_cross_post_future(task_id, future)
        future.add_done_callback(partial(_finalize_cross_post_future, task_id))
    except RuntimeError as exc:
        _unregister_cross_post_future(task_id)
        _cross_post_slots.release()
        logger.exception(
            f"failed to schedule cross-post, task_id: {task_id}, error: {exc}"
        )
        _patch_cross_post_state(
            task_id,
            cross_post_state=const.CROSS_POST_STATE_FAILED,
            cross_post_error=f"failed to schedule cross-post: {exc}",
            cross_post_owner=None,
        )
        return f"failed to schedule cross-post: {exc}"

    return None


def _run_pipeline(
    task_id,
    params: VideoParams,
    stop_at: str = "video",
    start_from: str = "script",
    voice_preview: dict | None = None,
    loomloom_video_request: loomloom.LoomLoomConfirmedVideoRequest | None = None,
    allow_server_file_input: bool = False,
    voxcpm_reference_audio: bytes | None = None,
    voxcpm_prompt_audio: bytes | None = None,
    voxcpm_prompt_text: str = "",
    jalapeno_video_endpoint: volcengine_seedance.SeedanceEndpoint | None = None,
    codex_image_context: codex_image.CodexImageContext | None = None,
):
    logger.info(
        f"start task: {task_id}, stop_at: {stop_at}, start_from: {start_from}"
    )

    # 审片后恢复渲染：从清单读回上一轮已经做好的产物，而不是重做一遍。
    # ``start_from`` 是 ``stop_at`` 的镜像，两者共用同一份阶段顺序定义。
    # 默认值 "script" 走的是和以前完全一样的路径——下面每个 runs() 都为真，
    # 没有任何分支被改变。
    # Resuming after a review: earlier stages are read back from the manifest
    # instead of being redone. ``start_from`` mirrors the ``stop_at`` that
    # already exists and shares its stage order. The default "script" makes
    # every runs() below true, so the untouched path behaves exactly as before.
    try:
        start_index = scene_manifest.stage_index(start_from, field="start_from")
        stop_index = scene_manifest.stage_index(stop_at, field="stop_at")
    except scene_manifest.SceneError as exc:
        return _mark_task_failed(task_id, "preflight", str(exc))
    if start_index > stop_index:
        return _mark_task_failed(
            task_id,
            "preflight",
            f"start_from {start_from!r} is after stop_at {stop_at!r}",
        )

    def runs(stage: str) -> bool:
        return scene_manifest.stage_index(stage) >= start_index

    # 只有真的要跳过阶段时才读清单，普通一次性生成完全不碰磁盘。
    resumed = scene_manifest.load(task_id) if start_index > 0 else {}

    sm.state.update_task(
        task_id, state=const.TASK_STATE_PROCESSING, progress=5,
        failed_stage=None, error=None, error_key=None, error_params=None,
        videos=[], combined_videos=[], warnings=None, failed_video_index=None,
        generation_started_at=time.time(),
    )

    generation_progress.stage("preparing")

    # Which model writes this run's script and keywords, decided once here and
    # carried down to both stages. Two reasons it is not read again later:
    # the stages must not end up on different providers, and a second task
    # that starts mid-run must not be able to change this one's.
    # getattr throughout: this runs for AudioRequest and SubtitleRequest as
    # well as VideoParams, and those two carry no video_terms at all.
    # 恢复渲染时脚本和关键词都已在清单里，不能再要求 LLM 凭据：审片后点"渲染"
    # 的用户可能早已把 Ollama 关掉了。
    # On resume both are already in the manifest, so no LLM credential is
    # required: whoever clicks Render after a review may have shut Ollama down.
    llm_needs_script = (
        runs("script") and not (getattr(params, "video_script", "") or "").strip()
    )
    llm_needs_terms = (
        runs("terms")
        and not getattr(params, "video_terms", None)
        and stop_at in {"terms", "materials", "video"}
        and getattr(params, "video_source", "") != "local"
    )
    try:
        llm_app_config = llm.resolve_llm_app_config(
            getattr(params, "llm_provider", ""),
            getattr(params, "llm_model", ""),
            app_config=config.snapshot_config_with_pending(config.app),
            # A caller who brought their own script and keywords never asks a
            # model for anything, so there is no key to insist on.
            require_credentials=llm_needs_script or llm_needs_terms,
        )
    except ValueError as exc:
        return _mark_task_failed(task_id, "preflight", str(exc))
    if llm_needs_script or llm_needs_terms:
        logger.info(f"llm provider for this task: {llm_app_config.get('llm_provider')}")

    if stop_at == "video" and params.subtitle_enabled:
        try:
            video.validate_subtitle_colors(params)
        except ValueError as exc:
            return _mark_task_failed(task_id, "preflight", str(exc))

    # 只有真的要去取素材时才检查素材供应商。恢复渲染用的是清单里已有的文件，
    # 不碰任何供应商，自然也不该要求它的 Key 或登录态仍然有效。
    # Only check material providers when materials will actually be fetched. A
    # resumed render reuses files already on disk, so it must not demand that
    # the provider's key or login still be valid.
    prepares_materials = stop_at in {"materials", "video"} and runs("materials")

    if prepares_materials and params.video_source not in _SUPPORTED_VIDEO_SOURCES:
        return _mark_task_failed(
            task_id, "preflight", f"unsupported video source: {params.video_source!r}"
        )

    if (
        prepares_materials
        and params.video_source == "volcengine_seedance"
        and not volcengine_seedance.is_enabled()
    ):
        return _mark_task_failed(
            task_id,
            "preflight",
            "Volcano Engine Seedance requires an Ark API key",
        )

    if prepares_materials and params.video_source == "codex_image":
        try:
            if codex_image_context is None:
                codex_image_context = codex_image.capture_context()
            codex_image.assert_current(codex_image_context)
        except codex_oauth.CodexError as exc:
            return _mark_task_failed(
                task_id,
                "preflight",
                str(exc),
                details={"error_key": exc.key, "error_params": exc.params},
            )

    if prepares_materials and params.video_source == "jalapeno":
        try:
            # WebUI 已确认的配置跟随任务；其它入口在预检时冻结一次，避免
            # 后续素材提交重新读取被别的请求改写的 Key、模型或规格。
            if jalapeno_video_endpoint is None:
                jalapeno_video_endpoint = jalapeno_video.endpoint()
        except jalapeno_video.JalapenoVideoError as exc:
            return _mark_task_failed(task_id, "preflight", str(exc))

    if prepares_materials and params.video_source == "infistar":
        try:
            if not infistar_video.is_enabled():
                raise infistar_video.InfistarVideoError("Infistar video generation requires an API key")
            infistar_video.model_id()
            if params.video_aspect not in {"16:9", "9:16"}:
                raise infistar_video.InfistarVideoError("Infistar video currently supports 16:9 and 9:16")
        except infistar_video.InfistarVideoError as exc:
            return _mark_task_failed(task_id, "preflight", str(exc))

    if (
        prepares_materials
        and params.video_source == "ofox"
        and not ofox.is_enabled()
    ):
        return _mark_task_failed(
            task_id,
            "preflight",
            "OFox video generation requires an OFox API key",
        )

    if (
        prepares_materials
        and params.video_source == "metaso_minimax"
        and not metaso_minimax.is_enabled()
    ):
        return _mark_task_failed(
            task_id,
            "preflight",
            "Metaso MiniMax requires an API key",
        )

    if (
        prepares_materials
        and params.video_source == "muapi"
        and not muapi.is_enabled()
    ):
        return _mark_task_failed(
            task_id,
            "preflight",
            "MuAPI video generation requires a MuAPI API key",
        )

    if (
        prepares_materials
        and params.video_source == "openai_image"
        and not material.is_openai_image_enabled(
            config.snapshot_config_with_pending(config.app)
        )
    ):
        return _mark_task_failed(
            task_id,
            "preflight",
            "OpenAI image source requires openai_image_base_url and "
            "openai_image_model in config.toml (openai_image_api_keys is "
            "optional for local gateways that need no auth)",
        )

    # 只有完整成片流程需要视频配乐供应商。尽早阻止缺少 Key 的完整任务，避免
    # 先消耗 LLM、TTS 和素材服务额度；中间产物接口仍可独立使用。
    video_music_provider = _VIDEO_MUSIC_PROVIDERS.get(params.bgm_type)
    video_music_enabled = (
        stop_at == "video"
        and video_music_provider is not None
        and bgm_service.should_use_bgm(params.bgm_type, params.bgm_volume)
    )
    if video_music_enabled:
        service = video_music_provider["service"]
        display_name = video_music_provider["display_name"]
        if not service.is_enabled():
            return _mark_task_failed(
                task_id,
                "preflight",
                f"{display_name} background music requires an API key",
            )

        # WebUI 会限制输入长度，但 API、CLI 和历史任务可以绕过前端控件。
        # 在生成脚本、配音和素材之前按供应商上限再次校验，避免完整视频合成后
        # 才由第三方请求拒绝。服务层仍保留同一校验，作为直接调用时的最后防线。
        music_prompt = _get_video_music_prompt(params)
        max_prompt_length = int(getattr(service, "MAX_PROMPT_LENGTH", 0) or 0)
        if max_prompt_length and len(music_prompt) > max_prompt_length:
            return _mark_task_failed(
                task_id,
                "preflight",
                (f"{display_name} music prompt exceeds {max_prompt_length} characters"),
            )

        # 供应商可以选择提供不计费的账号前置检查。检查函数只应抛出确定性
        # 错误；网络波动或权限范围无法确认时由服务层记录警告并继续实际生成。
        validate_access = getattr(service, "validate_generation_access", None)
        if callable(validate_access):
            try:
                validate_access()
            except video_music_provider["error_type"] as exc:
                return _mark_task_failed(task_id, "preflight", str(exc))

    # 只有 script/terms 中间产物不需要 FFmpeg（它们不生成音频或视频）。API、
    # CLI 和 WebUI 都通过这个共享入口执行任务，因此在此统一探测，而不是
    # 分别在各个入口重复检查，能保证三条路径的行为一致。放在配乐 Key 校验
    # 之后，是为了不改变那些校验原有的"最先失败"顺序和错误信息。
    if stop_at not in ("script", "terms") and not utils.check_ffmpeg_ready():
        return _mark_task_failed(
            task_id,
            "preflight",
            "ffmpeg is not available; install ffmpeg or set app.ffmpeg_path "
            "in config.toml to a working ffmpeg executable",
        )

    # 0b. 把这次用的画风钉在参数里，之后的每一步（写画面描述、出图、审片时
    # 重生成）都读它，不再各自去问"现在"的配置。
    pin_image_prompt_template(params)
    pin_image_model(params)

    # 1. Generate script
    if runs("script"):
        generation_progress.stage("script")
        video_script = generate_script(task_id, params)
        # The LLM adapter uses a leading "Error: " as its failure sentinel. A
        # user-provided script may legitimately quote that text anywhere, including
        # at the beginning, so only interpret it for an LLM-generated script.
        is_provider_error = (
            not (params.video_script or "").strip()
            and isinstance(video_script, str)
            and video_script.startswith("Error: ")
        )
        if not video_script or is_provider_error:
            error = (
                video_script.removeprefix("Error: ").strip()
                if is_provider_error
                else "failed to generate video script"
            )
            return _mark_task_failed(task_id, "script", error)
    else:
        video_script = str(resumed.get("script") or "").strip()
        if not video_script:
            return _mark_task_failed(
                task_id,
                "script",
                f"cannot start from {start_from!r}: this task has no saved script",
            )

    sm.state.update_task(task_id, state=const.TASK_STATE_PROCESSING, progress=10)

    if stop_at == "script":
        # The LLM is the last thing this run needed, so give the card back.
        llm.unload_ollama_model(llm_app_config)
        sm.state.update_task(
            task_id, state=const.TASK_STATE_COMPLETE, progress=100, script=video_script
        )
        return {"script": video_script}

    # 2. Generate terms
    video_terms = ""
    if not runs("terms"):
        # 关键词只用于取素材。恢复渲染时素材已经在清单里，读回来只是为了让
        # 场景列表和返回值保持完整，取不到也不该让渲染失败。
        # Keywords only drive material search. On resume the materials already
        # exist, so these are read back for completeness and their absence is
        # not a render failure.
        video_terms = resumed.get("search_terms") or ""
    else:
        # stage() 保持无条件调用：本地素材来源本来也会推进到这一步，把它挪进
        # 下面的 if 会悄悄改掉进度显示。
        # stage() stays unconditional: a local material source advanced to this
        # step before too, and moving it inside the if below would quietly
        # change the progress display.
        generation_progress.stage("terms")
        # 停在字幕那一步的也要出关键词——"先审提示词再出图"就停在那里,而它
        # 要给用户看的正是这批提示词。以前这里只有"要去取素材"的那几种落点,
        # 因为关键词的唯一用途就是取素材；现在它还有一个用途是先给人看。
        #
        # A run stopping at the subtitle stage needs the keywords too: that is
        # where prompts are reviewed, and they are what the user is shown.
        wants_terms = stop_at in {"terms", "materials", "video"} or (
            stop_at == "subtitle" and reviews_prompts_first(params)
        )
        if wants_terms and params.video_source != "local":
            video_terms = generate_terms(task_id, params, video_script)
            if not video_terms:
                return _mark_task_failed(
                    task_id,
                    "terms",
                    "failed to generate video search terms",
                )

    # 2b. Nothing after this point asks a model for words, and the stages that
    # follow want the card: a local image model needs about 13 GB resident and
    # Whisper wants its own, which a 14B model still holding 10 GB does not
    # leave. A no-op unless this run used Ollama — a hosted provider holds
    # nothing here, so a Claude run skips it.
    llm.unload_ollama_model(llm_app_config)

    # ``save_script_data`` 整体替换 script.json。恢复渲染时清单里已经有审片
    # 过的场景列表，再整体写一次会把它们连带清空，所以只有真正重新生成了
    # 脚本或关键词时才写。
    # ``save_script_data`` replaces script.json wholesale. On resume the
    # manifest already holds the reviewed scene list, and rewriting it would
    # take that list with it, so only write when script or terms were remade.
    if runs("terms"):
        save_script_data(task_id, video_script, video_terms, params)

    if stop_at == "terms":
        sm.state.update_task(
            task_id, state=const.TASK_STATE_COMPLETE, progress=100, terms=video_terms
        )
        return {"script": video_script, "terms": video_terms}

    sm.state.update_task(task_id, state=const.TASK_STATE_PROCESSING, progress=20)

    # 3. Generate audio
    sub_maker = None
    if runs("audio"):
        generation_progress.stage("audio")
        generate_audio_kwargs = {
            "voice_preview": voice_preview,
            "allow_server_file_input": allow_server_file_input,
        }
        if voxcpm_reference_audio is not None:
            generate_audio_kwargs["voxcpm_reference_audio"] = voxcpm_reference_audio
        if voxcpm_prompt_audio is not None:
            generate_audio_kwargs["voxcpm_prompt_audio"] = voxcpm_prompt_audio
            generate_audio_kwargs["voxcpm_prompt_text"] = voxcpm_prompt_text
        audio_file, audio_duration, sub_maker = generate_audio(
            task_id,
            params,
            video_script,
            **generate_audio_kwargs,
        )
        if not audio_file:
            return _mark_task_failed(
                task_id,
                "audio",
                "failed to prepare narration audio",
            )
    else:
        # 配音是渲染的时间基准，缺了它无法继续，也绝不悄悄重新合成一遍：
        # 换一次声音意味着字幕时间轴全部失效。
        # Narration is the render's time base. Without it there is nothing to
        # continue from, and it is never quietly re-synthesised: a new take
        # would invalidate every subtitle timing.
        audio_file, audio_duration = _resumed_audio(task_id, resumed, start_from)
        if not audio_file:
            return _mark_task_failed(
                task_id,
                "audio",
                f"cannot start from {start_from!r}: this task has no prepared "
                "narration audio on disk",
            )
        if resumed.get("audio_stale"):
            return _mark_task_failed(
                task_id,
                "audio",
                "the narration no longer matches the edited script; "
                "regenerate the audio before rendering",
            )

    sm.state.update_task(task_id, state=const.TASK_STATE_PROCESSING, progress=30)

    if stop_at == "audio":
        # Full video jobs apply gain in the final mixer. Audio-only exports have
        # no mixer, so apply it here to an owned output (never a custom input).
        audio_volume = 1.0 if params.voice_volume is None else float(params.voice_volume)
        if audio_volume != 1.0:
            descriptor, output_file = tempfile.mkstemp(
                prefix="audio-export-", suffix=".mp3", dir=utils.task_dir(task_id)
            )
            os.close(descriptor)
            export_ready = False
            try:
                export_ready = voice.apply_audio_volume(audio_file, output_file, audio_volume)
                if not export_ready:
                    return _mark_task_failed(task_id, "audio", "failed to apply audio export volume")
            finally:
                if not export_ready:
                    try:
                        os.remove(output_file)
                    except OSError as exc:
                        logger.warning(f"failed to remove incomplete audio export: {exc}")
            audio_file = output_file
        sm.state.update_task(
            task_id,
            state=const.TASK_STATE_COMPLETE,
            progress=100,
            audio_file=audio_file,
        )
        return {"audio_file": audio_file, "audio_duration": audio_duration}

    # 4. Generate subtitle
    if runs("subtitle"):
        generation_progress.stage("subtitle")
        subtitle_path = generate_subtitle(
            task_id, params, video_script, sub_maker, audio_file
        )
    else:
        # 字幕可以合法地不存在（用户关掉了字幕）。所以这里只做"有就限定路径、
        # 没有就当作没有字幕"，不把缺失当成错误。
        # Subtitles may legitimately be absent because the user turned them
        # off, so a missing file here means "no subtitles", not a failure.
        recorded_subtitle = resumed.get("subtitle_path")
        if not recorded_subtitle:
            # 和配音同一个原因：素材阶段半路失败的任务字幕已经出完了，只是
            # 还没被写进清单。
            fallback = path.join(utils.task_dir(task_id), "subtitle.srt")
            if path.isfile(fallback):
                recorded_subtitle = fallback
        try:
            subtitle_path = scene_manifest.resolve_task_file(
                task_id, recorded_subtitle
            )
        except scene_manifest.SceneError:
            subtitle_path = ""

    if stop_at == "subtitle":
        # 字幕关掉的时候没有字幕文件是**正确**结果，不是失败。
        #
        # 这个检查原来是无条件的，因为走到这里的只有"改了台词重新配音"那条
        # 路，而它总是开着字幕的。"先审提示词再出图"也停在这一步，于是一个
        # 关掉字幕的用户点生成，会收到一句"字幕生成失败"——而他根本没要字幕。
        #
        # A missing subtitle is the correct outcome when subtitles are off.
        # This check used to be unconditional because only the re-record path
        # stopped here, and that path always has subtitles on.
        if params.subtitle_enabled and not subtitle_path:
            return _mark_task_failed(
                task_id,
                "subtitle",
                "failed to generate subtitles; verify the subtitle provider and timeline",
            )
        # 审片中"改台词后重新配音"走的就是 start_from="audio" + stop_at="subtitle"。
        # 素材阶段不会执行，所以新的配音和字幕必须在这里写回清单，否则界面
        # 还显示旧配音，渲染也会继续被 audio_stale 拦住。
        # Re-narrating during a review is start_from="audio" with
        # stop_at="subtitle". The materials stage never runs, so the new audio
        # and subtitles are recorded here or the review would keep showing the
        # old take and the render would stay blocked on audio_stale.
        if runs("script") and reviews_prompts_first(params):
            # "先审提示词再出图"的落点。一张图都还没画，所以这里摆的是**位置**
            # 和每一段将要画的提示词；用户改完点头，才把它们排进出图队列。
            #
            # 只有整条跑下来的那一趟才写（``runs("script")``）。改台词之后
            # 重新配音走的是 start_from="audio",那一趟的场景早就有画面了,
            # 把它们换成空位等于把用户已经出好的图全丢掉。
            #
            # The checkpoint where prompts are reviewed before anything is
            # drawn. Only a full run writes these: re-recording the narration
            # comes through start_from="audio", whose scenes already have
            # pictures, and replacing them with empty slots would throw away
            # everything the user has drawn.
            # A scene plan written outside the app fixes the scenes itself.
            planned_lines = [
                str(one.get("narration") or "")
                for one in getattr(params, "scene_plan", None) or []
            ] or None
            scene_manifest.record_planned_scenes(
                task_id,
                video_script=video_script,
                video_terms=video_terms,
                audio_duration=audio_duration,
                clip_duration=getattr(params, "video_clip_duration", None),
                audio_file=audio_file,
                subtitle_path=subtitle_path,
                video_source=getattr(params, "video_source", "") or "",
                narrations=planned_lines,
            )
            _find_scenes_for_photos(task_id, params)
        elif runs("audio") and scene_manifest.load(task_id)["scenes"]:
            scene_manifest.record_audio_artifacts(
                task_id,
                audio_file=audio_file,
                audio_duration=audio_duration,
                subtitle_path=subtitle_path,
                script=video_script,
            )
        sm.state.update_task(
            task_id,
            state=const.TASK_STATE_COMPLETE,
            progress=100,
            subtitle_path=subtitle_path,
        )
        return {"subtitle_path": subtitle_path}

    sm.state.update_task(task_id, state=const.TASK_STATE_PROCESSING, progress=40)

    # 配音和字幕一出来就落盘，不等素材阶段成功。
    #
    # 以前恢复渲染需要的东西（配音、字幕、场景顺序）是在素材阶段**全部跑完
    # 之后**一次性写进清单的。文生图一张一张买，二十九张之后连接被掐断——
    # 那二十九张钱已经花了、文件也在盘上，但清单里一个字都没写：界面上这条
    # 任务是 "0 scenes"，点进去什么都没有，也没法从素材接着跑，用户只能从
    # 脚本整条重来，再把二十九张重新买一遍。
    #
    # 写在这里，素材阶段再怎么半路死掉，这条任务都还能从素材接着跑：配音不
    # 重配（重配一次字幕时间轴全废），已经出完的画面不重买。
    #
    # Record the narration and subtitles as soon as they exist, without
    # waiting for the materials stage to succeed. What a resumed render needs
    # used to be written in one go *after* materials finished; text-to-image
    # buys one picture at a time, so a connection dropped at the 29th left
    # those 29 paid for and on disk with nothing in the manifest — the task
    # read "0 scenes", opened empty, and could not be resumed from materials,
    # so the only way on was to start from the script and buy all 29 again.
    if runs("audio") or runs("subtitle"):
        scene_manifest.record_audio_artifacts(
            task_id,
            audio_file=audio_file,
            audio_duration=audio_duration,
            subtitle_path=subtitle_path,
            script=video_script,
        )

    # 5. Get video materials
    if not runs("materials"):
        # 恢复渲染必须按场景顺序读清单，而不是读上一轮的 ``materials``：
        # 用户在审片里换掉或重排过的结果只存在于场景列表里，读旧列表会把
        # 所有编辑悄悄丢掉——这正是这个功能要避免的事。
        # A resumed render reads the scene list, never the previous
        # ``materials``: replacements and reordering live only in the scenes,
        # and rendering from the old list would silently discard every edit.
        try:
            downloaded_videos = scene_manifest.materials_for_render(task_id)
            # 时间线上拖过入出点的任务会留下一张剪辑表，照它渲染。
            render_edit_list = scene_manifest.edit_list_for_render(task_id)
            if not render_edit_list:
                # 没拖过时自己铺一张：按场景列表上显示的时间段渲染。
                #
                # 不这么做的话，渲染器会把 12 段 5 秒画面拼成 60 秒，再把第
                # 1 段接到 64 秒旁白的尾巴上——用户在列表里数到 12 段，成片
                # 里却有 13 段、第一张图还出现两次，于是以为渲染器换掉了图
                # 片。审片的前提是"列表就是成片",所以这条路必须按列表渲染。
                #
                # Otherwise the renderer lays the 12 five-second clips end to
                # end for 60s and loops clip 1 to cover a 64s narration: the
                # list shows 12 scenes and the video holds 13, with the first
                # picture twice. A review is only meaningful if the list is
                # what renders, so a resumed render follows the list.
                try:
                    render_edit_list = timeline.auto_fit_edit_list(
                        task_id,
                        scene_manifest.load(task_id)["scenes"],
                        audio_duration=audio_duration,
                        clip_speed=getattr(params, "video_clip_speed", 1.0) or 1.0,
                        clip_duration=getattr(params, "video_clip_duration", None),
                    )
                except scene_manifest.SceneError as exc:
                    # 铺不出时间线时退回自动切片，并说清楚代价：成片的分段
                    # 会和场景列表不一致。因为一段素材读不出时长就让整次
                    # 渲染失败,比分段对不上糟得多。
                    logger.warning(
                        f"cannot lay the scenes across the narration ({exc}); "
                        "falling back to automatic slicing, so the rendered "
                        f"cuts may not match the scene list, task_id: {task_id}"
                    )
                    render_edit_list = []
        except scene_manifest.SceneError as exc:
            return _mark_task_failed(task_id, "materials", str(exc))
        logger.info(
            f"resuming with {len(downloaded_videos)} reviewed scenes, "
            f"task_id: {task_id}"
        )
        if render_edit_list:
            logger.info(
                f"rendering a timeline of {len(render_edit_list)} clips, "
                f"task_id: {task_id}"
            )
    else:
        # 新生成的素材不存在时间线编辑，渲染走原来的自动切片逻辑。
        render_edit_list = []
        generation_progress.stage("materials")
        downloaded_videos = get_video_materials(
            task_id,
            params,
            video_terms,
            audio_duration,
            loomloom_video_request=loomloom_video_request,
            **({"codex_image_context": codex_image_context}
               if codex_image_context is not None else {}),
            **({"jalapeno_video_endpoint": jalapeno_video_endpoint}
               if jalapeno_video_endpoint is not None else {}),
        )
        if not downloaded_videos:
            return _mark_task_failed(
                task_id,
                "materials",
                "failed to prepare video materials",
            )

        # 素材齐了就落盘一份场景清单。完整一次性生成也写，因为写了之后这次
        # 任务才可以被重新审片和重新渲染；失败只记警告，不能让一次已经花掉
        # 算力的生成因为写不了辅助清单而判负。
        # Record the scene list as soon as the materials exist. A one-click run
        # writes it too, because that is what later makes the run reviewable
        # and re-renderable. A failure only warns: a generation that already
        # spent the compute must not be failed over an auxiliary manifest.
        scene_manifest.record_prepared_artifacts(
            task_id,
            video_script=video_script,
            video_terms=video_terms,
            materials=downloaded_videos,
            audio_file=audio_file,
            audio_duration=audio_duration,
            subtitle_path=subtitle_path,
            video_source=getattr(params, "video_source", "") or "",
            clip_duration=getattr(params, "video_clip_duration", None),
        )

    if stop_at == "materials":
        # 返回值和任务状态都保持原样。恢复渲染需要的配音、字幕和场景顺序
        # 已经由上面的 record_prepared_artifacts 写进了任务清单，那里才是
        # 跨进程、跨 WebUI 重启都还在的那一份。
        # The return value and task state stay as they were: everything a
        # resumed render needs is already in the task manifest, which is the
        # copy that survives a WebUI restart.
        sm.state.update_task(
            task_id,
            state=const.TASK_STATE_COMPLETE,
            progress=100,
            materials=downloaded_videos,
        )
        return {"materials": downloaded_videos}

    sm.state.update_task(task_id, state=const.TASK_STATE_PROCESSING, progress=50)

    # 仅完整视频生成流程才需要处理视频拼接模式；
    # 这样可以避免 /subtitle 和 /audio 这类请求访问不存在的字段。
    if type(params.video_concat_mode) is str:
        params.video_concat_mode = VideoConcatMode(params.video_concat_mode)

    generation_progress.stage("rendering")
    # 6. Generate final videos
    partial_results = {}
    try:
        final_video_paths, combined_video_paths, generation_warnings = generate_final_videos(
            task_id,
            params,
            downloaded_videos,
            audio_file,
            subtitle_path,
            audio_duration,
            partial_results=partial_results,
            edit_list=render_edit_list or None,
        )
    except Exception as exc:
        logger.exception(f"video batch failed, task_id: {task_id}, error: {exc}")
        # Warnings for the failing clip do not describe any usable output.
        completed_count = len(partial_results.get("videos", []))
        partial_results["warnings"] = [
            warning for warning in partial_results.get("warnings", [])
            if warning.get("video_index", 0) <= completed_count
        ] or None
        return _mark_task_failed(
            task_id, "video", f"{type(exc).__name__}: {exc}", details=partial_results,
        )

    if not final_video_paths:
        return _mark_task_failed(
            task_id,
            "video",
            "failed to generate final video",
        )

    logger.success(
        f"task {task_id} finished, generated {len(final_video_paths)} videos."
    )

    # 7. 先完成视频生成任务，再按需提交跨平台发布。第三方上传可能耗时
    # 数分钟，不应阻塞视频结果返回，也不能反向影响已经生成的成片。
    cross_post_enabled = (
        upload_post.upload_post_service.is_configured()
        and upload_post.upload_post_service.auto_upload
    )
    platforms = (
        list(upload_post.upload_post_service.platforms) if cross_post_enabled else []
    )
    should_cross_post = cross_post_enabled and bool(platforms)
    if cross_post_enabled and not platforms:
        logger.warning(
            f"skip cross-post because no platforms are configured, task_id: {task_id}"
        )
    cross_post_state = const.CROSS_POST_STATE_PENDING if should_cross_post else None

    kwargs = {
        "videos": final_video_paths,
        "combined_videos": combined_video_paths,
        "script": video_script,
        "terms": video_terms,
        "audio_file": audio_file,
        "audio_duration": audio_duration,
        "subtitle_path": subtitle_path,
        "materials": downloaded_videos,
        "cross_post_state": cross_post_state,
        "cross_post_results": None,
        "cross_post_error": None,
        "cross_post_owner": _cross_post_process_owner if should_cross_post else None,
        "warnings": generation_warnings or None,
    }
    sm.state.update_task(
        task_id, state=const.TASK_STATE_COMPLETE, progress=100, **kwargs
    )

    if should_cross_post:
        scheduling_error = _schedule_cross_post(
            task_id=task_id,
            video_paths=final_video_paths,
            params=params,
            video_script=video_script,
            platforms=platforms,
            youtube_privacy_status=(
                upload_post.upload_post_service.youtube_privacy_status
            ),
            # 固定排队时的受众选择，之后修改 WebUI 不应改变已排队视频的声明。
            youtube_made_for_kids=(
                upload_post.upload_post_service.youtube_made_for_kids
            ),
        )
        # 队列满或线程池关闭属于同步可知的调度失败。任务状态已经由调度函数
        # 更新，这里同步修正返回快照，避免调用方收到与后续查询不一致的 pending。
        if scheduling_error:
            kwargs["cross_post_state"] = const.CROSS_POST_STATE_FAILED
            kwargs["cross_post_error"] = scheduling_error
            kwargs["cross_post_owner"] = None

    return kwargs


def _find_scenes_for_photos(task_id: str, params) -> None:
    """场景一切出来，就把"哪几段点了一个真实的名字"算好记下。

    只在这条片子定了"多少画面照着照片画"时才算。算在这里而不是点"开画"
    的时候：那时用户在等，而且每点一次算一遍，两次的答案不一样，上一次
    挑好的照片就对不上了。

    没算成不挡这条片子——配音、字幕、提示词都已经做完了。第一次点"开画"
    时会补算，那时没算成才报错（见 ``scene_editor.photo_candidates``）。
    """
    # 这里才导入：scene_editor 自己要导入这个模块。
    from app.services import cast, scene_editor

    # Who and what comes back in the pictures, from the plan or the language
    # model, while the scenes are new. Never stops the video.
    cast.after_scenes(task_id, params)

    planned = getattr(params, "scene_plan", None)
    if planned:
        # 分镜自己说了哪几段照着照片画、找什么：照它记，不问模型。
        named = scene_editor.keep_planned_photo_scenes(task_id, planned)
        # 写了地图的那几段现在就画上：不用出图模型，开画时跳过它们。
        maps = scene_editor.place_planned_maps(task_id, planned)
        if maps:
            logger.info(f"{maps} scenes of {task_id} show a map")
        cameras = scene_editor.place_planned_cameras(task_id, planned)
        if cameras:
            logger.info(f"{cameras} scenes of {task_id} have a camera move")
        from app.services import media_clip

        if media_clip.place_planned(task_id, planned):
            logger.info(f"{task_id} plays a media clip")
        logger.info(
            f"the scene plan draws {named} of {len(planned)} scenes of "
            f"{task_id} from a photo"
        )
        return
    if int(getattr(params, "photo_scene_percent", 0) or 0) <= 0:
        return

    try:
        found = scene_editor.photo_candidates(task_id, again=True)["scenes"]
    except Exception as exc:
        logger.warning(
            f"could not work out which scenes of {task_id} name something "
            f"real; it will be tried again when the pictures are drawn: {exc}"
        )
        return
    named = sum(1 for one in found if one["kind"] != "none")
    logger.info(
        f"{named} of {len(found)} scenes of {task_id} name a real person, "
        f"place or thing"
    )


def start(
    task_id,
    params: VideoParams,
    stop_at: str = "video",
    start_from: str = "script",
    voice_preview: dict | None = None,
    loomloom_video_request: loomloom.LoomLoomConfirmedVideoRequest | None = None,
    allow_server_file_input: bool = False,
    voxcpm_reference_audio: bytes | None = None,
    voxcpm_prompt_audio: bytes | None = None,
    voxcpm_prompt_text: str = "",
    jalapeno_video_endpoint: volcengine_seedance.SeedanceEndpoint | None = None,
    codex_image_context: codex_image.CodexImageContext | None = None,
):
    """
    执行任务流水线，并确保未预期异常也会转换成可查询的失败状态。

    ``allow_server_file_input`` 只供本机 CLI 使用。HTTP API 和 WebUI 必须保持
    默认值，让自定义音频始终受当前任务目录约束。
    """
    with generation_progress.task_scope(task_id):
        try:
            return _run_pipeline(
                task_id,
                params,
                stop_at=stop_at,
                start_from=start_from,
                voice_preview=voice_preview,
                loomloom_video_request=loomloom_video_request,
                allow_server_file_input=allow_server_file_input,
                voxcpm_reference_audio=voxcpm_reference_audio,
                voxcpm_prompt_audio=voxcpm_prompt_audio,
                voxcpm_prompt_text=voxcpm_prompt_text,
                **({"codex_image_context": codex_image_context}
                   if codex_image_context is not None else {}),
                **({"jalapeno_video_endpoint": jalapeno_video_endpoint}
                   if jalapeno_video_endpoint is not None else {}),
            )
        except Exception as exc:
            logger.exception(
                f"unexpected task pipeline failure, task_id: {task_id}, error: {exc}"
            )
            return _mark_task_failed(
                task_id,
                "pipeline",
                f"{type(exc).__name__}: {exc}",
            )


if __name__ == "__main__":
    task_id = "task_id"
    params = VideoParams(
        video_subject="金钱的作用",
        voice_name="zh-CN-XiaoyiNeural-Female",
        voice_rate=1.0,
    )
    start(task_id, params, stop_at="video")
