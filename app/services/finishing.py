"""成片精修：在 ffmpeg 里把拼好的画面、旁白和配乐做成一条"像样"的片子。

这是什么
--------
``video.generate_video`` 的另一条路，签名一样、返回值的含义一样。任务参数里
``finish_look`` 不为空时，``task.generate_final_videos`` 走这里；为空时走原来
那条 MoviePy 的路，一个字节都不变。

它做的事（一条真片子上量出来的问题 → 对应的处理）：

* 旁白只有 -31 LUFS，YouTube 按 -14 播 → 高通、去浑、提亮、压缩，再把整条
  混音两遍 ``loudnorm`` 到 -14 LUFS；
* 句子之间是纯数字静音 → 配乐垫在旁白下面约 11 LU，旁白响的时候再往下压
  （sidechain），停顿里自己浮上来；
* 画面平、数字味重 → 调色、暗角、胶片颗粒；
* 结尾硬切 → 淡出；画面比旁白短 → 最后一帧定住，等旁白说完再淡；
* 字幕 → 写成 ASS 交给 libass 烧（``utils/ass_subtitles.py``），包括"念到
  哪个词哪个词变色"、左上角的标题卡和片名；
* 从头到尾一个样 → 分镜（``scene_plan.py``）里写的导演项：片名、标题卡、
  重音、"这几段不要配乐"、环境声（声音在 ``sound_design.py`` 里合成）。

每一项都有开关，在 ``config.toml`` 的 ``[finish]`` 里；没写的项用下面
``DEFAULTS`` 里的值。

A second way to make the final file, entirely in ffmpeg: voice EQ and
compression, music ducked under the narration, two-pass loudness to -14 LUFS,
a colour grade with vignette and grain, a fade out after the narrator has
finished, and subtitles burned from an ASS file. A scene plan's direction is
carried out here too: its title and cards, impacts, music dropouts and
ambience. Used when the task's ``finish_look`` is set; the MoviePy renderer is
untouched and remains what runs when it is empty.
"""

from __future__ import annotations

import json
import math
import os
import re
import subprocess
import tempfile
import threading
from dataclasses import dataclass, field
from functools import lru_cache
from typing import Any, List, Optional, Sequence, Tuple

from loguru import logger

from app.config import config
from app.models.schema import VideoAspect, VideoParams
from app.services import bgm as bgm_service
from app.services import cold_open_score, moment_effects, scene_plan, sound_design
from app.services import sound_effects
from app.services import transition_sound as transition_sound_service
from app.services.utils import ass_subtitles
from app.utils import file_security, utils
from app.utils.subtitle_reader import moviepy_subtitles

# The cinematic look. Its colour is a 3D lookup table, because "keep the reds,
# mute everything else" is a decision about each colour and no ffmpeg filter
# makes it cleanly: hsvhold cannot tell a dark red coat from bright orange
# leaves. The table is written once to ``storage/looks`` and reused.
#
# For every colour, in this order:
#   1. How red it is: 1 within 12 degrees of hue 355, falling to 0 at 26, and
#      only for colours that have some saturation (0.30 to 0.55).
#   2. Saturation times 0.52 where it is not red, 1.22 where it is.
#   3. Exposure down 3%, then a soft S (60% straight, 40% smoothstep).
#   4. Teal into the shadows, warmth into the highlights, blacks lifted.
_CINEMATIC_LUT_SIZE = 49
_CINEMATIC_LUT_VERSION = 1


def _cinematic_colours(rgb):
    """``rgb`` is an (N, 3) array of colours from 0 to 1; the graded ones."""
    import numpy as np

    red, green, blue = rgb[:, 0], rgb[:, 1], rgb[:, 2]
    high, low = rgb.max(axis=1), rgb.min(axis=1)
    spread = high - low
    safe = np.where(spread > 0, spread, 1.0)
    hue = np.where(
        high == red, ((green - blue) / safe) % 6.0,
        np.where(high == green, (blue - red) / safe + 2.0, (red - green) / safe + 4.0),
    ) * 60.0
    hue = np.where(spread > 0, hue, 0.0)
    saturation = np.where(high > 0, spread / np.where(high > 0, high, 1.0), 0.0)
    away = np.abs(hue - 355.0)
    away = np.minimum(away, 360.0 - away)
    is_red = (np.clip(1.0 - (away - 12.0) / 14.0, 0.0, 1.0)
              * np.clip((saturation - 0.30) / 0.25, 0.0, 1.0))[:, None]
    luma = (rgb @ np.array([0.2126, 0.7152, 0.0722]))[:, None]
    out = luma + (rgb - luma) * (0.52 * (1.0 - is_red) + 1.22 * is_red)
    out = np.clip(out * 0.97, 0.0, 1.0)
    out = out * 0.60 + (out * out * (3.0 - 2.0 * out)) * 0.40
    shadows, highlights = (1.0 - luma) ** 2, luma ** 2
    out = (out + shadows * np.array([-0.022, 0.004, 0.030])
           + highlights * np.array([0.020, 0.008, -0.024]))
    return np.clip(0.015 + out * 0.985, 0.0, 1.0)


def _cinematic_lut() -> str:
    """The path of the cinematic look's table, written if it is not there."""
    import numpy as np

    size = _CINEMATIC_LUT_SIZE
    target = os.path.join(
        utils.storage_dir("looks", create=True),
        f"cinematic-v{_CINEMATIC_LUT_VERSION}-{size}.cube")
    if os.path.exists(target) and os.path.getsize(target) > 0:
        return target
    steps = np.linspace(0.0, 1.0, size)
    # A .cube file lists red fastest, then green, then blue.
    blue, green, red = np.meshgrid(steps, steps, steps, indexing="ij")
    graded = _cinematic_colours(
        np.stack([red.ravel(), green.ravel(), blue.ravel()], axis=1))
    partial = f"{target}.{os.getpid()}.part"
    with open(partial, "w", encoding="ascii", newline="\n") as handle:
        handle.write(f"LUT_3D_SIZE {size}\n")
        handle.write("\n".join(f"{r:.5f} {g:.5f} {b:.5f}" for r, g, b in graded))
        handle.write("\n")
    os.replace(partial, target)
    return target


# After the table: a warm glow around the highlights, made at a quarter of the
# size, and a faint flicker in the exposure. It is a small graph, not a chain;
# its labels start with ``cine_`` so nothing else can collide with them.
_CINEMATIC_GRADE = (
    "format=gbrp,split=2[cine_m][cine_b];"
    "[cine_b]scale=iw/4:ih/4:flags=area,"
    "curves=all='0/0 0.6/0 0.7/0.044 0.8/0.2 0.9/0.506 1/1',"
    "colorchannelmixer=rr=0.42:gg=0.33:bb=0.26,gblur=sigma=9,"
    "scale=iw*4:ih*4:flags=bilinear,format=gbrp[cine_g];"
    "[cine_m][cine_g]blend=all_mode=addition,format=yuv420p,"
    "eq=eval=frame:brightness='0.006*sin(n*2.1)*sin(n*0.37)'"
)

# 调色。"clean" 是什么都不调：只要声音、淡入淡出和字幕。
#
# cold_documentary 是在一条悬疑纪录片上调出来、用户看过说好的那一套：
# 略降饱和、暗部偏冷、亮部偏暖。
LOOKS: dict[str, dict[str, Any]] = {
    "clean": {"label": "Clean (no colour grade)", "grade": "", "texture": False},
    "cold_documentary": {
        "label": "Cold documentary",
        "grade": (
            "eq=contrast=1.05:saturation=0.82,"
            "colorbalance=rs=-0.03:bs=0.04:rm=-0.02:bm=0.02:rh=0.03:bh=-0.02"
        ),
        "texture": True,
    },
    "warm": {
        "label": "Warm",
        "grade": (
            "eq=contrast=1.04:saturation=1.04,"
            "colorbalance=rs=0.02:bs=-0.03:rm=0.02:bm=-0.02:rh=0.03:bh=-0.03"
        ),
        "texture": True,
    },
    "vivid": {
        "label": "Vivid",
        "grade": "eq=contrast=1.06:saturation=1.18",
        "texture": False,
    },
    # Red is the only colour left standing: a thriller's grade. Its vignette is
    # deeper and its grain a little coarser than the other looks'.
    "cinematic": {
        "label": "Cinematic (red on muted)",
        "lut": _cinematic_lut,
        "grade": _CINEMATIC_GRADE,
        "texture": True,
        "vignette": "PI/4.6",
        "grain": 6,
    },
    "noir": {
        "label": "Black and white",
        "grade": "hue=s=0,eq=contrast=1.1",
        "texture": True,
    },
}

DEFAULTS: dict[str, Any] = {
    # 旁白的高通、均衡和压缩。
    "voice_processing": True,
    # 旁白响的时候把配乐往下压。
    "music_ducking": True,
    # 整条片子的响度（LUFS）。0 = 不做响度归一。
    "loudness": -14.0,
    # 胶片颗粒的强度，0 = 不加。只在带质感的调色上用。
    "grain": 5,
    "vignette": True,
    # 开头淡入、结尾淡出各多少秒，0 = 不要。开头默认不淡入：第一句是钩子，
    # 第一帧就该是亮的。
    "fade_in": 0.0,
    "fade_out": 2.0,
    # 让写脚本的模型挑三到五处，在左上角打出标题卡。分镜自己带了导演项的
    # 片子不问模型，照分镜来。
    "title_cards": True,
    # 分镜里写的重音、环境声、"这几段不要配乐"、片名：照着做。
    "sound_design": True,
    # 词的时间从哪来：cues = 按字幕文件摊；whisper = 再跑一遍语音识别对齐。
    "word_timing": "whisper",
    # "念到哪个词哪个词变色"那种字幕要不要全大写。
    "subtitle_uppercase": True,
    # 变色变成什么颜色；空 = 自己挑一个和字幕颜色分得开的。
    "highlight_color": "",
    "crf": 19,
    "preset": "medium",
}

# 旁白处理完之后的响度，配乐相对它的位置。
_VOICE_LUFS = -18.0
_MUSIC_BELOW_VOICE = 10.0
# ``bgm_volume`` 的这个值对应"比旁白低 10 LU"（句子之间浮上来的那个位置；
# 旁白响的时候还要再压七八个分贝）。
_REFERENCE_BGM_VOLUME = 0.2
# 滑块每变一个分贝，配乐只变这么多。照实算的话 5% 就是再低 12 dB，压完之后
# 比旁白低三十多 LU——实测就是听不见，整条片子等于没有配乐。
# How much of the slider's change in dB reaches the music. Taken at face value
# a 5% setting put the music 36 LU under the voice once ducked: inaudible.
_BGM_VOLUME_SLOPE = 0.3
# 片子的最后一帧最多定住多久，等旁白说完、配乐淡掉。
_MAX_END_HOLD_SECONDS = 6.0
_TITLE_CARD_SECONDS = 6.0
# A stat stays while its line is spoken, within these.
_STAT_SHORTEST_SECONDS = 2.2
_STAT_LONGEST_SECONDS = 5.0
# A title on black takes the silence before its scene when there is at least
# this much; otherwise this long from the start of the scene.
_BLACK_TITLE_SHORTEST_SECONDS = 1.8
_BLACK_TITLE_SECONDS = 3.8
# After a cold-open score the music starts this long after the title appears,
# and takes this long to come up.
_MUSIC_AFTER_TITLE_SECONDS = 1.5
_MUSIC_IN_SECONDS = 4.0
# The score is written for a mix at this loudness; the narration is mixed at
# ``_VOICE_LUFS`` before the whole is brought up.
_SCORE_MIX_LUFS = -14.0
_TITLE_CARD_MIN_VIDEO_SECONDS = 60.0
_TITLE_CARDS_FILE = "title-cards.json"
#: The direction made by hand in the editor (see :func:`direct_by_hand`).
_DIRECTION_FILE = "direction.json"
#: What an entry of that file can be, and which of them last from one moment
#: to another instead of landing on one.
HAND_KINDS = ("title", "stat", "impact", "music_off", "ambience", "effect", "fx")
HAND_SPANS = ("title", "stat", "music_off", "ambience", "fx")
#: A phrase is as many words as it takes to be found nowhere earlier.
_PHRASE_WORDS = (4, 14)

_VOICE_CHAIN = (
    "highpass=f=70,"
    "equalizer=f=250:t=q:w=1:g=-2,"
    "equalizer=f=3500:t=q:w=1.2:g=2.5,"
    "acompressor=threshold=-24dB:ratio=3:attack=8:release=180:makeup=6dB"
)
_STEREO_48K = "aformat=sample_rates=48000:channel_layouts=stereo"


class FinishError(RuntimeError):
    """精修这一遍没做成。消息里带着 ffmpeg 自己说的那几句。"""


def look_of(params: Any) -> str:
    """这条片子要哪一种调色；空串 = 不走精修。认不出来的名字直接报错。"""
    look = str(getattr(params, "finish_look", "") or "").strip()
    if look and look not in LOOKS:
        raise FinishError(
            f"unknown finish look {look!r}; pick one of: {', '.join(LOOKS)} "
            "(or leave it empty for the classic render)"
        )
    return look


def wanted(params: Any) -> bool:
    return bool(look_of(params))


def setting(name: str) -> Any:
    """``[finish]`` 里的一项；没写、或者写坏了，用默认值。"""
    default = DEFAULTS[name]
    section = getattr(config, "finish", None) or {}
    value = section.get(name, default)
    try:
        if isinstance(default, bool):
            return value if isinstance(value, bool) else str(value).strip().lower() in (
                "1", "true", "yes", "on")
        if isinstance(default, int):
            return int(value)
        if isinstance(default, float):
            return float(value)
    except (TypeError, ValueError):
        logger.warning(f"[finish] {name} = {value!r} is not usable; using {default!r}")
        return default
    return str(value)


def _ffmpeg() -> str:
    return utils.get_ffmpeg_binary()


@lru_cache(maxsize=8)
def _filters(binary: str) -> str:
    result = subprocess.run(
        [binary, "-hide_banner", "-filters"], capture_output=True, text=True,
        encoding="utf-8", errors="replace", check=False, timeout=30,
    )
    return result.stdout or ""


def _has_filter(name: str) -> bool:
    return bool(re.search(rf"^\s*\S+\s+{re.escape(name)}\s", _filters(_ffmpeg()), re.M))


def _run(arguments: Sequence[str], *, what: str, cwd: Optional[str] = None) -> str:
    """跑一次 ffmpeg，返回它写在 stderr 上的东西；失败就带着原话报错。"""
    command = [_ffmpeg(), "-hide_banner", "-nostdin", "-y", *arguments]
    result = subprocess.run(
        command, capture_output=True, text=True, encoding="utf-8",
        errors="replace", check=False, cwd=cwd or None,
    )
    if result.returncode != 0:
        tail = (result.stderr or "").strip()[-1200:]
        raise FinishError(f"ffmpeg failed while {what}: {tail}")
    return result.stderr or ""


def _loudness_report(stderr: str) -> dict:
    """``loudnorm=print_format=json`` 写在 stderr 末尾的那一段。"""
    found = re.findall(r"\{[^{}]*\"input_i\"[^{}]*\}", stderr, re.S)
    if not found:
        raise FinishError("ffmpeg reported no loudness measurement")
    return json.loads(found[-1])


def _measure(path: str, chain: str = "", seconds: float = 0.0) -> float:
    """这个文件（过了 ``chain`` 之后）的整体响度，LUFS。静音返回 ``-inf``。"""
    filters = ",".join(part for part in (_STEREO_48K, chain,
                                         "loudnorm=print_format=json") if part)
    arguments = ["-i", path]
    if seconds > 0:
        arguments = ["-t", f"{seconds:.2f}", *arguments]
    report = _loudness_report(_run(
        [*arguments, "-vn", "-af", filters, "-f", "null", "-"],
        what=f"measuring {os.path.basename(path)}",
    ))
    try:
        return float(report.get("input_i"))
    except (TypeError, ValueError):
        return float("-inf")


def _decibels(value: float) -> str:
    return f"{max(-60.0, min(40.0, value)):.2f}dB"


def _quoted(path: str) -> str:
    """滤镜参数里的一个路径：正斜杠，冒号转义，外面包单引号。"""
    return "'" + str(path).replace("\\", "/").replace(":", "\\:").replace("'", "") + "'"


def _music_file(params: VideoParams, override: Optional[str]) -> str:
    """和原来那条路同一套规则：``None`` 照参数解析，``""`` 就是不要。"""
    if not bgm_service.should_use_bgm(params.bgm_type, params.bgm_volume):
        if params.bgm_type:
            logger.info(
                "skipping background music because volume is not positive: "
                f"type={params.bgm_type}, volume={params.bgm_volume}"
            )
        return ""
    if override is not None:
        return override
    from app.services import video as video_service

    return video_service.get_bgm_file(bgm_type=params.bgm_type, bgm_file=params.bgm_file)


def _fade_seconds(params: VideoParams, name: str, default: float) -> float:
    """How long the music takes to come in or go out; a video made before
    there was a choice has the usual length."""
    try:
        seconds = float(getattr(params, name, None))
    except (TypeError, ValueError):
        return default
    return min(20.0, max(0.0, seconds))


def _cut_sounds(params: VideoParams, times, names) -> dict[str, List[float]]:
    if not times or float(params.transition_sound_volume or 0) <= 0:
        return {}
    from app.services import video as video_service

    video_wide = (
        str(params.transition_sound or "")
        if transition_sound_service.should_use_transition_sound(
            params.transition_sound, params.transition_sound_volume)
        else ""
    )
    return video_service._resolve_cut_sounds(
        list(times), list(names) if names else None, video_wide)


def mix_graph(
    *,
    duration: float,
    voice_gain: float,
    music_gain: Optional[float],
    cut_sounds: Sequence[Tuple[int, Sequence[float]]] = (),
    cut_volume: float = 0.0,
    voice_processing: bool = True,
    ducking: bool = True,
    music_off: Sequence[Tuple[float, float]] = (),
    hits: Optional[Tuple[int, Sequence[float]]] = None,
    beds: Sequence[Tuple[int, Sequence[Tuple[float, float]]]] = (),
    score: Optional[Tuple[int, float, float]] = None,
    music_fade_in: float = 0.0,
    music_fade_out: float = 3.0,
    hit_gains: Sequence[float] = (),
    effects: Sequence[tuple] = (),
) -> str:
    """混音那张滤镜图。输入 0 是旁白，1 是配乐（有的话），后面是转场音效。

    ``music_off`` 是配乐让开的那几段；``hits`` 是重音那个输入和它落在哪几秒；
    ``beds`` 是每一种环境声的输入（循环着读）和它响的那几段。

    ``score`` is the cold-open score: its input, the gain it takes in dB and
    the second its title lands on. The music then starts from its beginning
    just after the title instead of at the first frame, and the score gives
    way a little under the narration.

    ``music_fade_in`` and ``music_fade_out`` are how long the music takes to
    come in at the start and to go out at the end. ``hit_gains`` is the dB
    each impact of ``hits`` is moved by (none = all at the usual level), and
    an entry of ``beds`` may carry a third value, the dB of that ambience.

    出来两路一样的：``[mix]`` 写成文件，``[meter]`` 只是量响度。
    """
    voice = [_STEREO_48K]
    if voice_processing:
        voice.append(_VOICE_CHAIN)
    voice.append(f"volume={_decibels(voice_gain)}")
    # 垫到整条片子那么长：让位那一节是跟着旁白走的，旁白一结束它就停，
    # 配乐会跟着在最后一个字上被掐掉，而不是淡出去。
    # Padded to the full length: the ducker ends with its key, which cut the
    # music off on the narrator's last word instead of letting it fade.
    voice.append(f"apad=whole_dur={duration:.3f}")
    parts: List[str] = []
    layers = ["[voice]"]
    keys = (["[key]"] if music_gain is not None else []) + (["[scorekey]"] if score else [])
    if not keys:
        parts.append(f"[0:a]{','.join(voice)}[voice]")
    else:
        parts.append(
            f"[0:a]{','.join(voice)},asplit={len(keys) + 1}[voice]{''.join(keys)}")
    if score:
        parts.append(
            f"[{score[0]}:a]{_STEREO_48K},volume={_decibels(score[1])}[scoreraw]")
        parts.append(
            "[scoreraw][scorekey]sidechaincompress=threshold=0.04:ratio=2:attack=30:"
            "release=500[score]")
        layers.append("[score]")
    if music_gain is not None:
        music = [_STEREO_48K, f"volume={_decibels(music_gain)}"]
        if score:
            enters = score[2] + _MUSIC_AFTER_TITLE_SECONDS
            music.append(f"adelay={int(round(enters * 1000))}:all=1")
            music.append(f"afade=t=in:st={enters:.3f}:d={_MUSIC_IN_SECONDS:.1f}")
        elif music_fade_in > 0:
            # Under a cold-open score the music already comes in after the title.
            music.append(f"afade=t=in:st=0:d={min(music_fade_in, duration / 2):.3f}")
        riding = sound_design.music_filter(music_off)
        if riding:
            music.append(riding)
        # 淡的是整条时间线的结尾，不是每一遍循环的结尾。
        fade = min(max(0.0, music_fade_out), duration / 2)
        music.append(f"atrim=duration={duration:.3f}")
        if fade > 0:
            music.append(f"afade=t=out:st={max(0.0, duration - fade):.3f}:d={fade:.3f}")
        parts.append(f"[1:a]{','.join(music)}[bed]")
        if ducking:
            # 压七八个分贝：旁白底下还听得见有音乐，停顿里它自己浮上来。
            parts.append(
                "[bed][key]sidechaincompress=threshold=0.05:ratio=4:attack=40:"
                "release=700[music]"
            )
        else:
            parts.append("[key]anullsink")
            parts.append("[bed]anull[music]")
        layers.append("[music]")
    for input_index, windows, *bed_gain in beds:
        if not windows:
            continue
        louder = f"volume={_decibels(bed_gain[0])}," if bed_gain and bed_gain[0] else ""
        parts.append(
            f"[{input_index}:a]{_STEREO_48K},{sound_design.bed_filter(windows)},"
            f"{louder}atrim=duration={duration:.3f}[amb{input_index}]"
        )
        layers.append(f"[amb{input_index}]")
    placed = [(index, times, max(0.0, cut_volume), (), ()) for index, times in cut_sounds]
    if hits and hits[1]:
        placed.append((hits[0], hits[1], 1.0, tuple(hit_gains), ()))
    # A sound effect: its input, when each use of it starts, its dB and, for
    # one that was cut shorter, how much of it is heard (0 = all of it).
    for index, times, gains, *cuts in effects:
        if times:
            placed.append((index, times, 1.0, tuple(gains),
                           tuple(cuts[0]) if cuts else ()))
    for input_index, times, volume, gains, heard in placed:
        names = [f"[cut{input_index}x{n}]" for n in range(len(times))]
        parts.append(
            f"[{input_index}:a]{_STEREO_48K},volume={volume:.3f},"
            f"asplit={len(times)}{''.join(f'[raw{input_index}x{n}]' for n in range(len(times)))}"
        )
        for n, at in enumerate(times):
            moved = (f",volume={_decibels(gains[n])}"
                     if n < len(gains) and gains[n] else "")
            cut = ""
            if n < len(heard) and heard[n] > 0:
                # Cut short: it ends there on a short fade, not on a click.
                fade = min(EFFECT_FADE, heard[n] / 2)
                cut = (f"atrim=duration={heard[n]:.3f},"
                       f"afade=t=out:st={heard[n] - fade:.3f}:d={fade:.3f},")
            parts.append(
                f"[raw{input_index}x{n}]{cut}adelay={max(0, int(round(at * 1000)))}:all=1"
                f"{moved}{names[n]}"
            )
        layers.extend(names)
    mixed = "".join(layers)
    # normalize=0：amix 默认会把每一路除以路数，旁白就又小下去了。
    parts.append(
        f"{mixed}amix=inputs={len(layers)}:normalize=0:duration=longest,"
        f"apad,atrim=duration={duration:.3f},asplit=2[mix][meter_in]"
    )
    parts.append("[meter_in]loudnorm=print_format=json[meter]")
    return ";".join(parts)


def picture_filters(
    *, look: str, duration: float, subtitle_file: str = "", fonts_dir: str = "",
    hold: float = 0.0,
    effects: Sequence[Tuple[float, float, str, float]] = (),
    size: Tuple[int, int] = (1080, 1920), fps: float = 30.0,
) -> str:
    """画面那一串滤镜：调色、暗角、颗粒、字幕、淡入淡出。

    ``hold`` 是最后一帧要定住多少秒：画面比旁白短的时候，等旁白说完再淡出，
    而不是把最后几个字一起淡掉。``duration`` 是定住之后的总长。
    """
    spec = LOOKS[look]
    chain: List[str] = []
    if hold > 0.05:
        # 多垫半秒，由编码时的 -t 截齐：宁可多一帧，不能少一帧露出黑。
        chain.append(f"tpad=stop_mode=clone:stop_duration={hold + 0.5:.3f}")
    # The effects that move the frame (a shake, a zoom punch) come first: what
    # is laid over the picture afterwards does not shake with it.
    moving = moment_effects.moving_filter(effects, size[0], size[1], fps)
    if moving:
        chain.append(moving)
    if spec.get("lut"):
        chain.append(f"lut3d=file={_quoted(spec['lut']())}:interp=tetrahedral")
    if spec["grade"]:
        chain.append(spec["grade"])
    if spec["texture"]:
        if setting("vignette"):
            # PI/4.5 实测太暗。
            chain.append(f"vignette=angle={spec.get('vignette', 'PI/7')}")
        grain = setting("grain")
        if grain > 0:
            grain = max(grain, int(spec.get("grain", 0)))
            chain.append(f"noise=c0s={min(grain, 40)}:c0f=t+u")
    # The effects on a moment (a flash, a glitch, black and white), over the
    # finished look and under the captions, which they leave alone.
    chain.extend(moment_effects.colour_filters(effects, size[0]))
    if subtitle_file:
        fonts = f":fontsdir={_quoted(fonts_dir)}" if fonts_dir else ""
        chain.append(f"ass={_quoted(subtitle_file)}{fonts}")
    fade_in, fade_out = setting("fade_in"), setting("fade_out")
    if fade_in > 0 and duration > fade_in * 2:
        chain.append(f"fade=t=in:st=0:d={fade_in:.2f}")
    if fade_out > 0 and duration > fade_out * 2:
        chain.append(f"fade=t=out:st={duration - fade_out:.3f}:d={fade_out:.2f}")
    from app.services import video as video_service

    chain.append(video_service._BT709_VIDEO_FILTER)
    chain.append("format=yuv420p")
    return ",".join(chain)


def _font_family(font_path: str) -> str:
    from PIL import ImageFont

    try:
        return str(ImageFont.truetype(font_path, 20).getname()[0])
    except Exception as exc:
        raise FinishError(
            f"the subtitle font cannot be read: {os.path.basename(font_path)} ({exc})"
        ) from exc


def _contrast_colour(colour: str) -> str:
    """字幕是白的就用黄的点亮，字幕本身就是暖色就用白的。"""
    text = str(colour or "").strip().lstrip("#")
    try:
        red, green, blue = (int(text[at:at + 2], 16) for at in (0, 2, 4))
    except ValueError:
        return "#FFD73F"
    return "#FFD73F" if blue > 150 else "#FFFFFF"


def design_of(params: Any) -> str:
    """The design this video's title, cards and stats are drawn in: a key of
    ``ass_subtitles.DESIGNS``. One that is not known is the documentary one."""
    name = str(getattr(params, "title_design", "") or "").strip()
    return name if name in ass_subtitles.DESIGNS else "documentary"


# A round, heavy face for the kids' design, the first of these the machine has.
_KIDS_FONTS = (("ARLRDBD.TTF", "Arial Rounded MT Bold"),
               ("comicbd.ttf", "Comic Sans MS"))


def _card_font(design: str = "documentary") -> Tuple[str, int]:
    """标题卡和片名用什么字体、横向压到百分之几。

    Windows 自带的 Bahnschrift 是 DIN 那一路的字，压到 78% 就是纪录片里常见的
    窄体标题字。别的系统上没有它：用字幕的字体，不压。

    The kids' design has a round face instead, never squeezed.
    """
    windows = os.environ.get("WINDIR") or os.environ.get("SystemRoot") or ""
    if design == "kids":
        for file_name, family in _KIDS_FONTS:
            if windows and os.path.isfile(os.path.join(windows, "Fonts", file_name)):
                return family, 100
        return "", 100
    if windows and os.path.isfile(os.path.join(windows, "Fonts", "bahnschrift.ttf")):
        return "Bahnschrift", 78
    return "", 100


def _serif_font() -> str:
    """The serif a stat's figure and a title on black are set in: an
    old-style face that ships with Windows. ``""`` elsewhere, which falls back
    to the card font."""
    windows = os.environ.get("WINDIR") or os.environ.get("SystemRoot") or ""
    for file_name, family in (("pala.ttf", "Palatino Linotype"),
                              ("constan.ttf", "Constantia"),
                              ("georgia.ttf", "Georgia")):
        if windows and os.path.isfile(os.path.join(windows, "Fonts", file_name)):
            return family
    return ""


def subtitle_style(params: VideoParams) -> ass_subtitles.Style:
    """把任务里的字幕设置翻成 ASS 的样式。"""
    font_name = params.font_name or "STHeitiMedium.ttc"
    font_path = file_security.resolve_path_within_directory(utils.font_dir(), font_name)
    mode = str(getattr(params, "subtitle_display_mode", "sentence") or "sentence")
    background = params.text_background_color
    box = ""
    if isinstance(background, str) and background.strip():
        box = background.strip()
    elif background is True:
        box = "#000000"
    highlight = str(setting("highlight_color") or "").strip()
    design = design_of(params)
    card_font, card_squeeze = _card_font(design)
    return ass_subtitles.Style(
        design=design,
        card_font=card_font,
        card_squeeze=card_squeeze,
        serif_font=_serif_font(),
        font=_font_family(font_path),
        # libass 的字号是"上沿到下沿"，PIL 的是 em：同一个数字看起来小一圈。
        size=round(float(params.font_size or 60) * 1.12, 1),
        color=params.text_fore_color or "#FFFFFF",
        outline_color=params.stroke_color or "#000000",
        outline=float(params.stroke_width or 0),
        shadow=0 if box else 3,
        box_color=box,
        position=str(params.subtitle_position or "bottom"),
        custom_position=float(params.custom_position or 70.0),
        highlight_color=highlight or _contrast_colour(params.text_fore_color or "#FFFFFF"),
        uppercase=mode == "highlight" and setting("subtitle_uppercase"),
        pop=mode == "highlight"
        or str(getattr(params, "subtitle_animation", "none") or "none") != "none",
    )


def _spoken_words(audio_path: str) -> List[Tuple[float, float, str]]:
    """跑一遍 whisper，要每个词的起止时间。跑不了就报错，不悄悄换办法。"""
    from app.services import subtitle as whisper

    if whisper.WhisperModel is None or not whisper._ensure_model_loaded():
        raise FinishError(
            "[finish] word_timing is \"whisper\" but the whisper model cannot be "
            "loaded; set it to \"cues\" or fix the [whisper] settings"
        )
    segments, _ = whisper.model.transcribe(
        audio_path, beam_size=5, word_timestamps=True, vad_filter=True,
        vad_parameters=dict(min_silence_duration_ms=500),
    )
    spoken = []
    for segment in segments:
        for word in segment.words or []:
            if word.word.strip():
                spoken.append((float(word.start), float(word.end), word.word.strip()))
    return spoken


_SPOKEN_WORDS_FILE = "spoken-words.json"


def _spoken_words_once(audio_path: str, task_dir: str) -> List[Tuple[float, float, str]]:
    """同一条配音只听一遍：结果存在任务目录里，配音文件变了才重听。

    Recognition takes a minute or two for a long narration; the result is kept
    beside the video and reused until the audio file changes.
    """
    # 编辑器的预览和出片可能同时要这份结果：排队，后到的那个等前一个听完，
    # 直接读它存下的，不再听第二遍。
    # 已经听过的不排队：不然别的片子正在听的那几分钟里，这一条明明有现成的
    # 结果，编辑器的请求也得跟着等。
    saved = _saved_spoken_words(audio_path, task_dir)
    if saved is not None:
        return saved
    with _LISTENING:
        saved = _saved_spoken_words(audio_path, task_dir)
        if saved is not None:
            return saved
        logger.info("timing the subtitle words against the narration (whisper)")
        spoken = _spoken_words(audio_path)
        target = os.path.join(task_dir, _SPOKEN_WORDS_FILE)
        partial = f"{target}.{os.getpid()}.{threading.get_ident()}.part"
        with open(partial, "w", encoding="utf-8") as handle:
            json.dump({"audio": _audio_stamp(audio_path), "words": spoken}, handle,
                      ensure_ascii=False)
        os.replace(partial, target)
        return spoken


def spoken_words(audio_path: str, folder: str) -> List[Tuple[float, float, str]]:
    """Every word heard in ``audio_path`` with its start and end, heard once
    and kept in ``folder``. Raises :class:`FinishError` when the speech model
    cannot be loaded."""
    return _spoken_words_once(audio_path, folder)


_LISTENING = threading.Lock()


def _audio_stamp(audio_path: str) -> list:
    stat = os.stat(audio_path)
    return [int(stat.st_size), int(stat.st_mtime)]


def _saved_spoken_words(
    audio_path: str, task_dir: str,
) -> Optional[List[Tuple[float, float, str]]]:
    """这条配音已经听过的结果；没听过、或者配音换过了，是 ``None``。"""
    try:
        with open(os.path.join(task_dir, _SPOKEN_WORDS_FILE), encoding="utf-8") as handle:
            saved = json.load(handle)
        if saved.get("audio") == _audio_stamp(audio_path):
            return [(float(a), float(b), str(c)) for a, b, c in saved["words"]]
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        pass
    return None


def _script_of(task_dir: str, params: VideoParams) -> Tuple[str, str]:
    """``(题目, 脚本)``。任务目录里的清单比参数里的新。"""
    subject = str(getattr(params, "video_subject", "") or "")
    script = str(getattr(params, "video_script", "") or "")
    manifest = os.path.join(task_dir, "script.json")
    try:
        with open(manifest, encoding="utf-8") as handle:
            saved = json.load(handle)
        script = str(saved.get("script") or script)
        subject = str((saved.get("params") or {}).get("video_subject") or subject)
    except (OSError, ValueError):
        pass
    return subject, script


@dataclass
class Direction:
    """分镜里的导演项，换算成了成片上的秒数。什么都没写就是全空的。"""

    # 这条片子的导演是不是分镜管的：是的话标题卡照它来，不问模型。
    planned: bool = False
    title: Optional[ass_subtitles.Title] = None
    # ``(几秒, 大字, 小字)``
    cards: List[Tuple[float, str, str]] = field(default_factory=list)
    hits: List[float] = field(default_factory=list)
    music_off: List[Tuple[float, float]] = field(default_factory=list)
    beds: dict = field(default_factory=dict)
    timelines: List[ass_subtitles.Timeline] = field(default_factory=list)
    stats: List[ass_subtitles.Stat] = field(default_factory=list)
    # A score from the first frame up to the title: ``(the second the title
    # appears, the seconds the pictures change before it)``.
    score: Optional[Tuple[float, List[float]]] = None
    # Made by hand, an impact or an ambience can be louder or quieter than
    # usual. ``hit_gains``: ``{second: dB}`` for the impacts that are;
    # ``bed_groups``: ``[(kind, dB, windows)]``, every ambience window by its
    # level (empty = all of ``beds`` at the usual level).
    hit_gains: dict = field(default_factory=dict)
    bed_groups: List[Tuple[str, float, List[Tuple[float, float]]]] = field(
        default_factory=list)
    # Sound effects from the catalogue (``sound_effects``), made by hand:
    # ``(the second its point lands on, its name, dB)``.
    effects: List[Tuple[float, str, float]] = field(default_factory=list)
    # The ones cut shorter: how many seconds are heard, by ``(second, name)``.
    effect_cuts: dict = field(default_factory=dict)
    # Effects on a moment of the picture (``moment_effects``), made by hand:
    # ``(from, to, its name, how strong)``.
    fx: List[Tuple[float, float, str, float]] = field(default_factory=list)

    @property
    def sounds(self) -> bool:
        return bool(self.hits or self.music_off or any(self.beds.values())
                    or self.score or self.effects)


def _plan_scenes(task_dir: str, params: VideoParams) -> List[dict]:
    """这条片子的分镜（没有就是空的）。任务目录里的清单比参数里的新。"""
    scenes = getattr(params, "scene_plan", None)
    try:
        with open(os.path.join(task_dir, "script.json"), encoding="utf-8") as handle:
            saved = (json.load(handle).get("params") or {}).get("scene_plan")
        if saved:
            scenes = saved
    except (OSError, ValueError, AttributeError):
        pass
    return [scene for scene in scenes or [] if isinstance(scene, dict)]


def direct(
    scenes: Sequence[dict], words: Sequence[ass_subtitles.Word], duration: float,
) -> Direction:
    """把分镜每一段的导演项落到时间上。

    每一段靠它自己的旁白在念出来的词里找位置，所以在编辑器里挪过、拆过画面
    都不影响；旁白被改掉、找不到的那一段，它的导演项不做，并且在日志里说。

    Places each scene's direction in time by finding its narration among the
    spoken words. A scene whose narration is no longer spoken is skipped and
    named in the log.
    """
    if not scene_plan.directed(scenes):
        return Direction()
    found = Direction(planned=True)
    if not words:
        return found
    places = ass_subtitles.locate_lines(
        words, [str(scene.get("narration") or "") for scene in scenes])
    sound = setting("sound_design")
    found.timelines = _timelines(scenes, places, duration)
    # When the narration before each scene stops: a title on black sits in
    # the silence between that and its own scene.
    quiet_since: List[float] = []
    spoken_until = 0.0
    for place in places:
        quiet_since.append(spoken_until)
        if place is not None:
            spoken_until = max(spoken_until, place[1])
    for number, (scene, place) in enumerate(zip(scenes, places), start=1):
        wanted = scene.get("direction") or {}
        if not wanted:
            continue
        if place is None:
            logger.warning(
                f"scene {number}'s direction ({', '.join(wanted)}) is not carried "
                "out: its narration is not in the recording any more"
            )
            continue
        start, end = place
        card = wanted.get("card")
        if isinstance(card, dict) and card.get("title"):
            found.cards.append(
                (start, str(card["title"]), str(card.get("subtitle") or "")))
        stat = wanted.get("stat")
        if isinstance(stat, dict) and stat.get("figure"):
            found.stats.append(ass_subtitles.Stat(
                start,
                min(max(end + 0.25, start + _STAT_SHORTEST_SECONDS),
                    start + _STAT_LONGEST_SECONDS, duration - 2.5),
                str(stat["figure"]), str(stat.get("caption") or "")))
        title = wanted.get("title")
        if isinstance(title, dict) and title.get("text"):
            shown = (max(0.0, start - 0.15), min(end + 0.55, duration - 2.5))
            on_black = title.get("on") == "black"
            if on_black:
                # In the silence before the scene when there is enough of it;
                # otherwise over the scene's first seconds.
                quiet = (quiet_since[number - 1] + 0.15, start - 0.1)
                if quiet[1] - quiet[0] >= _BLACK_TITLE_SHORTEST_SECONDS:
                    shown = quiet
                else:
                    shown = (shown[0], min(shown[1], shown[0] + _BLACK_TITLE_SECONDS))
            found.title = ass_subtitles.Title(
                shown[0], shown[1], str(title["text"]),
                str(title.get("tagline") or ""), on_black=on_black)
            landing = max(0.0, shown[0] if on_black else start - 0.1)
            if sound and title.get("score"):
                if cold_open_score.possible(landing):
                    found.score = (landing, [
                        before[0] for before in places[:number - 1]
                        if before is not None and before[0] < landing])
                else:
                    logger.warning(
                        f"the cold-open score is left out: the title comes "
                        f"{landing:.1f} seconds in, and a score needs "
                        f"{cold_open_score.SHORTEST_SECONDS:g}")
            if sound and not found.score:
                found.hits.append(landing)
        # Effects on the picture (``moment_effects``): seen, so they do not
        # wait on the sound design setting.
        for effect in wanted.get("effects") or []:
            name = str(effect.get("name") or "")
            if name not in moment_effects.EFFECTS:
                continue
            if effect.get("at") == "whole":
                span = (start, end)
            else:
                at = end if effect.get("at") == "end" else max(0.0, start - 0.05)
                span = (at, at + float(
                    effect.get("seconds") or moment_effects.EFFECTS[name][2]))
            found.fx.append((span[0], min(span[1], duration), name,
                             moment_effects.strength_of(effect.get("strength", 1.0))))
        if not sound:
            continue
        # Sound effects of the catalogue (``sound_effects``): the point of
        # each lands where the scene starts to be spoken, or where it ends.
        for one in wanted.get("sounds") or []:
            if one.get("name"):
                found.effects.append((
                    end + 0.05 if one.get("at") == "end" else max(0.0, start - 0.05),
                    str(one["name"]), piece_level(one)))
        if wanted.get("impact") == "start":
            found.hits.append(max(0.0, start - 0.1))
        elif wanted.get("impact") == "end":
            found.hits.append(end + 0.05)
        if wanted.get("music") == "off":
            found.music_off.append((start, end))
        if wanted.get("ambience") in sound_design.BED_RMS_DB:
            found.beds.setdefault(wanted["ambience"], []).append((start, end))
    return _settled(found, duration)


def _settled(found: Direction, duration: float) -> Direction:
    """What is left once the things that would land on each other are sorted
    out. The same for a plan's direction and for one made by hand."""
    # One stat leaves before the next one comes.
    found.stats.sort(key=lambda stat: stat.start)
    for stat, after in zip(found.stats, found.stats[1:]):
        stat.end = min(stat.end, after.start - 0.15)
    # 片名和"这一句开头落一记"会落在同一处：只落一记，不然就是两倍响。
    hits: List[float] = []
    # Up to its title the score has its own impacts.
    scored_until = found.score[0] + 1.0 if found.score else -1.0
    for at in sorted(at for at in found.hits if scored_until < at < duration - 1.0):
        if not hits or at - hits[-1] > 0.2:
            hits.append(at)
    found.hits = hits
    found.hit_gains = {at: found.hit_gains[at] for at in hits if at in found.hit_gains}
    found.effects = sorted(one for one in found.effects if 0.0 <= one[0] < duration)
    found.fx = sorted(one for one in found.fx if one[1] - one[0] >= 0.05)
    found.music_off = sound_design.merged(found.music_off, gap=4.0)
    found.beds = {kind: sound_design.merged(windows, gap=2.0)
                  for kind, windows in found.beds.items()}
    found.bed_groups = [
        (kind, level, sound_design.merged(windows, gap=2.0))
        for kind, level, windows in found.bed_groups if windows]
    return found


#: How far from its usual level a piece made by hand may be set, in dB.
LEVEL_RANGE = (-18.0, 6.0)


#: A sound effect is not cut shorter than this, and a cut one fades for this long.
EFFECT_SHORTEST = 0.2
EFFECT_FADE = 0.08


def piece_length(entry: dict) -> float:
    """How many seconds of a sound effect cut shorter are heard, or 0 for
    all of it."""
    try:
        length = float(entry.get("length") or 0.0)
    except (TypeError, ValueError):
        return 0.0
    return max(EFFECT_SHORTEST, length) if length > 0 else 0.0


def heard_seconds(seconds: float, length: float) -> float:
    """How long a sound of ``seconds`` is heard for when cut to ``length``."""
    return round(min(seconds, length), 3) if 0 < length < seconds else seconds


def piece_level(entry: dict) -> float:
    """The level a piece of direction made by hand asks for, in dB (0 = the
    usual one), kept inside :data:`LEVEL_RANGE`."""
    try:
        level = float(entry.get("level") or 0.0)
    except (TypeError, ValueError):
        return 0.0
    return min(LEVEL_RANGE[1], max(LEVEL_RANGE[0], level))


def _timelines(
    scenes: Sequence[dict], places: Sequence[Optional[Tuple[float, float]]],
    duration: float,
) -> List[ass_subtitles.Timeline]:
    """The plan's timeline dates, grouped into the strips that show them.

    A strip opens a moment before its first event is spoken and stays through
    every scene after it, dated or not, until the end of a scene marked
    ``"end"`` - or of its last event's scene when none is. Each strip has its
    own axis, from its earliest date to its latest, and an event sits on it
    where its date falls.
    """
    found: List[ass_subtitles.Timeline] = []
    events: List[Tuple[float, float, dict, float]] = []

    def close(until: float) -> None:
        if not events:
            return
        years = [when for _, _, _, when in events]
        low, high = min(years), max(years)
        start = max(0.0, events[0][0] - 0.3)
        end = min(until, duration - 2.5)
        if end - start >= 2.0:
            found.append(ass_subtitles.Timeline(
                start, end,
                [ass_subtitles.TimelineEvent(
                    at, str(event.get("date") or ""), str(event.get("label") or ""),
                    (when - low) / (high - low) if high > low else 0.5)
                 for at, _, event, when in events if at < end],
                str(int(low)), str(int(high)) if int(high) != int(low) else ""))
        events.clear()

    for scene, place in zip(scenes, places):
        event = (scene.get("direction") or {}).get("timeline")
        if not isinstance(event, dict) or place is None:
            continue
        start, end = place
        when = scene_plan.timeline_when(event.get("date"))
        if when is not None:
            events.append((start, end, event, when))
        if event.get("end"):
            close(end + 0.4)
    if events:
        close(events[-1][1] + 1.0)
    return found


# --------------------------------------------------------------------------
# Direction made by hand in the editor
#
# A scene plan ties its direction to scenes. A video with no plan has none to
# tie it to, and one that has a plan can only be directed scene by scene. So
# what the editor adds is kept in ``direction.json`` the way a title card is
# kept: as the words the narration is saying, plus how far from them. It then
# stays on those words when a line is recorded again, a pause is spliced in
# or the pictures are moved.
#
#     [{"id": "9c1e", "kind": "impact", "phrase": "He starts to dig", "offset": -0.1},
#      {"id": "a802", "kind": "music_off", "phrase": "...", "offset": 0.0,
#       "until": "...", "until_offset": 1.2}]
#
# While the file is there it decides the title, the stats and the sounds, and
# the plan's own are not used. Cards stay in ``title-cards.json``; the dates
# of a timeline strip stay in the plan.
# --------------------------------------------------------------------------


def phrase_at(words: Sequence[ass_subtitles.Word], at: int) -> Optional[str]:
    """Words from word ``at`` on, enough of them to be found nowhere earlier
    in the narration; ``None`` when they are said the same way earlier."""
    start = words[at].start
    for count in range(_PHRASE_WORDS[0], _PHRASE_WORDS[1] + 1):
        phrase = " ".join(str(word.text) for word in words[at: at + count])
        if ass_subtitles.find_phrase(words, phrase) == start:
            return phrase
    return None


def anchor(
    words: Sequence[ass_subtitles.Word], time: float,
) -> Optional[Tuple[str, float]]:
    """``(phrase, offset)`` for a moment of the video: the words that start
    nearest to it and how many seconds after they start (before, when it is
    negative). ``None`` when the narration has no words to tie it to.

    The nearest, not the last ones said: an impact put a moment before a
    sentence belongs to that sentence, and has to move with it when a pause
    is spliced in ahead of it."""
    spoken = [at for at, word in enumerate(words) if ass_subtitles._key(word.text)]
    if not spoken:
        return None
    nearest = min(
        range(len(spoken)),
        key=lambda place: abs(float(words[spoken[place]].start) - float(time)))
    # The words said there may be said the same way earlier: tie it to the
    # ones before them, and failing that to the ones after.
    order = list(range(nearest, -1, -1)) + list(range(nearest + 1, len(spoken)))
    for place in order:
        at = spoken[place]
        phrase = phrase_at(words, at)
        if phrase is not None:
            return phrase, round(float(time) - float(words[at].start), 3)
    return None


def anchored(
    words: Sequence[ass_subtitles.Word], phrase: Any, offset: Any = 0.0,
) -> Optional[float]:
    """The moment an :func:`anchor` names, or ``None`` when its words are not
    in the narration any more."""
    start = ass_subtitles.find_phrase(words, str(phrase or ""))
    if start is None:
        return None
    try:
        return float(start) + float(offset or 0.0)
    except (TypeError, ValueError):
        return float(start)


def hand_entries(task_dir: str) -> Optional[List[dict]]:
    """The direction made by hand, or ``None`` when there is none and the
    scene plan decides. A file that cannot be read is ignored, and said."""
    path = os.path.join(task_dir, _DIRECTION_FILE)
    if not os.path.isfile(path):
        return None
    try:
        with open(path, encoding="utf-8") as handle:
            saved = json.load(handle)
    except (OSError, ValueError) as exc:
        logger.warning(f"{_DIRECTION_FILE} cannot be read and is ignored: {exc}")
        return None
    return [entry for entry in saved or [] if isinstance(entry, dict)]


def directs(task_dir: str, params: Optional[VideoParams]) -> bool:
    """Whether this video has direction to place: its plan's, or by hand."""
    return bool(hand_entries(task_dir)) or scene_plan.directed(
        _plan_scenes(task_dir, params))


def placed_entries(
    entries: Sequence[dict], words: Sequence[ass_subtitles.Word],
) -> List[Tuple[dict, Optional[float], Optional[float]]]:
    """``(entry, start, end)`` for each entry made by hand. ``start`` is
    ``None`` when its words are not said any more; ``end`` is ``None`` for
    one that lands on a moment."""
    found = []
    for entry in entries:
        start = anchored(words, entry.get("phrase"), entry.get("offset"))
        end = None
        if start is not None:
            start = max(0.0, start)
            if entry.get("kind") in HAND_SPANS:
                end = anchored(words, entry.get("until"), entry.get("until_offset"))
                if end is None or end <= start:
                    start = end = None
        found.append((entry, start, end))
    return found


def direct_by_hand(
    entries: Sequence[dict], words: Sequence[ass_subtitles.Word], duration: float,
    scenes: Sequence[dict] = (),
) -> Direction:
    """The direction made by hand, placed in time: what :func:`direct` gives
    for a scene plan. The plan's cards and timeline strips are kept (cards
    have their own file); its title, stats and sounds give way to these."""
    planned = direct(scenes, words, duration)
    found = Direction(
        planned=planned.planned, cards=planned.cards, timelines=planned.timelines)
    if not words:
        return found
    sound = setting("sound_design")
    levelled: dict = {}
    for entry, start, end in placed_entries(entries, words):
        kind = str(entry.get("kind") or "")
        if start is None:
            logger.warning(
                f"the {kind.replace('_', ' ')} made in the editor is not carried "
                f"out: its words ({entry.get('phrase')!r}) are not in the "
                "recording any more")
            continue
        if kind == "title":
            if found.title is not None or not entry.get("text"):
                continue
            on_black = entry.get("on") == "black"
            found.title = ass_subtitles.Title(
                start, min(end, duration - 2.5), str(entry["text"]),
                str(entry.get("tagline") or ""), on_black=on_black)
            landing = start if on_black else start + 0.05
            if sound and entry.get("score"):
                if cold_open_score.possible(landing):
                    found.score = (landing, [
                        place[0] for place in ass_subtitles.locate_lines(
                            words, [str(scene.get("narration") or "") for scene in scenes])
                        if place is not None and place[0] < landing])
                else:
                    logger.warning(
                        f"the cold-open score is left out: the title comes "
                        f"{landing:.1f} seconds in, and a score needs "
                        f"{cold_open_score.SHORTEST_SECONDS:g}")
        elif kind == "stat":
            if entry.get("figure"):
                found.stats.append(ass_subtitles.Stat(
                    start, min(end, duration - 2.5), str(entry["figure"]),
                    str(entry.get("caption") or "")))
        elif kind == "fx":
            # Seen, not heard: it does not wait on the sound design setting.
            if entry.get("fx") in moment_effects.EFFECTS:
                found.fx.append((start, min(end, duration), str(entry["fx"]),
                                 moment_effects.strength_of(entry.get("strength", 1.0))))
        elif not sound:
            continue
        elif kind == "impact":
            found.hits.append(start)
            if piece_level(entry):
                found.hit_gains[start] = piece_level(entry)
        elif kind == "effect":
            if entry.get("sound"):
                found.effects.append((start, str(entry["sound"]), piece_level(entry)))
                if piece_length(entry):
                    found.effect_cuts[(start, str(entry["sound"]))] = piece_length(entry)
        elif kind == "music_off":
            found.music_off.append((start, end))
        elif kind == "ambience" and entry.get("sound") in sound_design.BED_RMS_DB:
            found.beds.setdefault(entry["sound"], []).append((start, end))
            levelled.setdefault((entry["sound"], piece_level(entry)), []).append((start, end))
    found.bed_groups = [
        (kind, level, windows) for (kind, level), windows in sorted(levelled.items())]
    return _settled(found, duration)


def seeded(direction: Direction, words: Sequence[ass_subtitles.Word]) -> List[dict]:
    """A placed direction written the way one made by hand is kept: what
    ``direction.json`` starts from when a plan's direction is first changed
    in the editor. Cards and timeline strips are not in it."""
    entries: List[dict] = []

    def one(kind: str, start: float, end: Optional[float] = None, **more: Any) -> None:
        tied = anchor(words, start)
        until = anchor(words, end) if end is not None else None
        if tied is None or (end is not None and until is None):
            return
        entry = {"id": f"plan-{len(entries) + 1}", "kind": kind,
                 "phrase": tied[0], "offset": tied[1]}
        if until is not None:
            entry.update(until=until[0], until_offset=until[1])
        entry.update(more)
        entries.append(entry)

    title = direction.title
    if title is not None:
        one("title", title.start, title.end, text=title.text, tagline=title.tagline,
            on="black" if title.on_black else "picture", score=bool(direction.score))
    for stat in direction.stats:
        one("stat", stat.start, stat.end, figure=stat.figure, caption=stat.caption)
    for at in direction.hits:
        one("impact", at)
    for start, end in direction.music_off:
        one("music_off", start, end)
    for kind in sorted(direction.beds):
        for start, end in direction.beds[kind]:
            one("ambience", start, end, sound=kind)
    for at, name, level in direction.effects:
        one("effect", at, sound=name, **({"level": level} if level else {}),
            **({"length": direction.effect_cuts[(at, name)]}
               if (at, name) in direction.effect_cuts else {}))
    for start, end, name, strength in direction.fx:
        one("fx", start, end, fx=name,
            **({"strength": strength} if abs(strength - 1.0) >= 0.01 else {}))
    return entries


def directed_as_made(
    task_dir: str, params: Optional[VideoParams],
    words: Sequence[ass_subtitles.Word], duration: float,
) -> Direction:
    """This video's direction placed in time: the one made by hand when
    there is one, the scene plan's otherwise."""
    scenes = _plan_scenes(task_dir, params)
    entries = hand_entries(task_dir)
    if entries is None:
        return direct(scenes, words, duration)
    return direct_by_hand(entries, words, duration, scenes)


def hand_items(
    task_dir: str, params: Optional[VideoParams],
    words: Sequence[ass_subtitles.Word], duration: float,
) -> List[dict]:
    """The direction as things the editor can pick up and move: one for each
    entry made by hand, or for each the plan places when none was. An entry
    whose words are not said any more has no ``start``."""
    entries = hand_entries(task_dir)
    if entries is None:
        entries = seeded(direct(_plan_scenes(task_dir, params), words, duration), words)
    items = []
    for entry, start, end in placed_entries(entries, words):
        item = {key: value for key, value in entry.items()
                if key not in ("phrase", "offset", "until", "until_offset")}
        item["start"] = None if start is None else round(start, 3)
        if entry.get("kind") in HAND_SPANS:
            item["end"] = None if end is None else round(end, 3)
        if entry.get("kind") == "fx":
            item["label"] = moment_effects.EFFECTS.get(
                str(entry.get("fx") or ""), ("effect",))[0]
        if entry.get("kind") == "effect":
            try:
                sound = sound_effects.known(str(entry.get("sound") or ""))
                item.update(label=sound["label"], seconds=sound["seconds"],
                            lands=sound["lands"], heard=heard_seconds(
                                sound["seconds"], piece_length(entry)))
            except sound_effects.SoundEffectError:
                # Its file was taken away: shown, so that it can be changed.
                item.update(label="missing sound", seconds=1.0, lands=0.0, heard=1.0,
                            missing=True)
        items.append(item)
    return items


def title_cards(
    task_dir: str, params: VideoParams, words: Sequence[ass_subtitles.Word],
    duration: float, planned: Optional[Sequence[Tuple[float, str, str]]] = None,
    ask: bool = True,
) -> List[ass_subtitles.TitleCard]:
    """这条片子的标题卡。

    分镜自己管导演的片子（``planned`` 不是 ``None``）：照分镜写的那几张来，
    不问模型。

    其余的，挑哪几处是模型定的，定完存在任务目录的 ``title-cards.json`` 里：
    以后每次重新出片用的都是同一份，想改就改这个文件（删掉它就重新挑一遍，
    写成 ``[]`` 就是不要）。每一张都要在旁白里找到它那句话才显示——找不到的
    那张不显示，并且在日志里说是哪一张。这个文件在的时候，它说了算，分镜里
    的也让它。
    """
    if not setting("title_cards") or not words:
        return []
    saved_path = os.path.join(task_dir, _TITLE_CARDS_FILE)
    chosen: Optional[list] = None
    if os.path.isfile(saved_path):
        try:
            with open(saved_path, encoding="utf-8") as handle:
                chosen = json.load(handle)
        except (OSError, ValueError) as exc:
            logger.warning(f"{_TITLE_CARDS_FILE} cannot be read and is ignored: {exc}")
            return []
    elif planned is not None:
        return _placed_cards(
            [(start, {"title": title, "subtitle": subtitle})
             for start, title, subtitle in planned], duration)
    elif not ask:
        # 编辑器的预览：还没挑过就是还没有，不为了看一眼去问模型。
        return []
    elif duration >= _TITLE_CARD_MIN_VIDEO_SECONDS:
        subject, script = _script_of(task_dir, params)
        if not script.strip():
            return []
        from app.services import llm

        try:
            chosen = llm.generate_title_cards(subject, script)
        except Exception as exc:
            # 标题卡是锦上添花：模型没答上来不该让一条已经渲到最后一步的片子
            # 失败。不存文件，下次出片再问一次。
            logger.warning(f"no title cards this time, the model did not answer: {exc}")
            return []
        with open(saved_path, "w", encoding="utf-8") as handle:
            json.dump(chosen, handle, ensure_ascii=False, indent=2)
        logger.info(f"chose {len(chosen)} title cards, saved to {_TITLE_CARDS_FILE}")
    found: List[Tuple[float, dict]] = []
    for entry in chosen or []:
        if not isinstance(entry, dict):
            continue
        start = ass_subtitles.find_phrase(words, str(entry.get("phrase") or ""))
        if start is None:
            logger.warning(
                f"title card {entry.get('title')!r} is not shown: its phrase "
                f"{entry.get('phrase')!r} is not in the narration"
            )
            continue
        found.append((start, entry))
    return _placed_cards(found, duration)


def _placed_cards(
    found: List[Tuple[float, dict]], duration: float,
) -> List[ass_subtitles.TitleCard]:
    """``(几秒, {"title", "subtitle"})`` 排成不互相叠着的标题卡。"""
    # 给的顺序不一定是念到的顺序：先按时间排，再判断叠不叠。不排的话，
    # 排在后面、念得却更早的那张会被当成"和上一张叠了"悄悄丢掉。
    found = sorted(found, key=lambda item: item[0])
    cards: List[ass_subtitles.TitleCard] = []
    for start, entry in found:
        # 两张不叠在一起，也不拖到片尾的淡出里。
        if cards and start < cards[-1].end + 1.0:
            logger.warning(
                f"title card {entry.get('title')!r} is not shown: it would overlap "
                f"{cards[-1].title!r}"
            )
            continue
        end = min(start + _TITLE_CARD_SECONDS, duration - 2.5)
        if end - start < 2.0:
            continue
        cards.append(ass_subtitles.TitleCard(
            start, end, str(entry.get("title") or ""), str(entry.get("subtitle") or "")))
    return cards


def _strict_captions(params: VideoParams, cues: Sequence) -> bool:
    """字幕是不是"念到哪个词哪个词变色"那一类：它们非要真的词时间不可。"""
    mode = str(getattr(params, "subtitle_display_mode", "sentence") or "sentence")
    return bool(params.subtitle_enabled) and bool(cues) and mode != "sentence"


def narration_words(
    params: VideoParams, subtitle_path: str, audio_path: str, task_dir: str,
    precise: bool = False, listen: bool = True,
) -> Tuple[list, List[ass_subtitles.Word]]:
    """``(字幕, 带时间的词)``。

    词的时间先从字幕里摊；"念到哪个词哪个词变色"的字幕、以及分镜带着导演项
    的片子（``precise``），再拿语音识别对一遍——很多配音不给每个词的时间，
    字幕里的时间是按字数估的，实测能差到两秒，重音落在那上面就是错的。

    识别跑不了的时候：变色字幕照旧报错（它没有别的办法）；导演项退回估的
    时间，在日志里说一声。
    """
    cues = []
    if subtitle_path and os.path.exists(subtitle_path):
        cues = moviepy_subtitles(subtitle_path)
    words = ass_subtitles.words_from_cues(cues)
    strict = _strict_captions(params, cues)
    if listen and words and (strict or precise) and setting("word_timing") == "whisper":
        try:
            words = ass_subtitles.align_spoken_words(
                words, _spoken_words_once(audio_path, task_dir))
        except FinishError as exc:
            if strict:
                raise
            logger.warning(
                f"the direction is timed from the subtitle estimates, not the "
                f"recording: {exc}"
            )
    return cues, words


def waits_for_listening(
    params: VideoParams, subtitle_path: str, audio_path: str, task_dir: str,
) -> bool:
    """编辑器要把这条片子的导演项摆对位置，是不是得先听一遍配音。

    听一遍要几分钟，所以编辑器不在请求里做：这里说"要"，它就放到后台去听
    （:func:`listen`），听完再来拿。已经听过的、用不着听的，都是"不要"。
    """
    if setting("word_timing") != "whisper":
        return False
    if not (subtitle_path and os.path.exists(subtitle_path)):
        return False
    directed = directs(task_dir, params)
    chosen = os.path.isfile(os.path.join(task_dir, _TITLE_CARDS_FILE))
    if not directed and not (
            chosen and _strict_captions(params, moviepy_subtitles(subtitle_path))):
        return False
    return _saved_spoken_words(audio_path, task_dir) is None


def listen(audio_path: str, task_dir: str) -> None:
    """把配音听一遍、存下每个词的时间。出片时用的就是这一份，不再听第二遍。"""
    _spoken_words_once(audio_path, task_dir)


def editor_direction(
    params: VideoParams, subtitle_path: str, audio_path: str, task_dir: str,
    voice_seconds: float,
) -> dict:
    """成片里会加上去的片名、标题卡和声音，各在第几秒——给编辑器预览用。

    和 :func:`render` 走的是同一套：同一份分镜、同一份词时间、同一个
    :func:`direct`。两处不一样：这里不问模型要标题卡（还没挑过就是没有），
    片长按旁白算（成片的画面还没合出来）。这里**从不**去听配音（那要几分钟，
    见 :func:`waits_for_listening`）：听过就用听到的，没听过位置照字幕估的
    时间摆，返回里的 ``timing`` 说是哪一种。

    What the finished video will add and when, for the editor's preview. The
    same plan, word timings and :func:`direct` as the render.
    """
    directed = directs(task_dir, params)
    fade_out = setting("fade_out")
    duration = max(0.0, float(voice_seconds)) + (fade_out if fade_out > 0 else 0.3)
    heard = (
        setting("word_timing") == "whisper"
        and _saved_spoken_words(audio_path, task_dir) is not None
    )
    cues, words = narration_words(
        params, subtitle_path, audio_path, task_dir, precise=directed, listen=heard)
    # 听过不等于用了：只有带导演项的分镜和逐词变色的字幕才照听到的时间摆。
    heard = heard and bool(words) and (directed or _strict_captions(params, cues))
    direction = directed_as_made(task_dir, params, words, duration)
    cards = title_cards(
        task_dir, params, words, duration,
        planned=direction.cards if direction.planned else None, ask=False)
    design = design_of(params)
    font, squeeze = _card_font(design)
    title = direction.title
    if title is not None and title.end - title.start < 1.0:
        title = None
    top = top_captions = False
    if (direction.timelines or direction.stats) and params.subtitle_enabled and cues:
        try:
            top_captions = ass_subtitles.timeline_on_top(subtitle_style(params), True)
        except Exception as exc:  # a missing caption font is the render's to report
            logger.warning(f"the timeline is previewed at the bottom: {exc}")
        top = top_captions and bool(direction.timelines)
    return {
        "planned": direction.planned,
        # Made by hand in the editor: the plan's title, stats and sounds are
        # not used any more. ``items`` is what the editor moves either way.
        "by_hand": hand_entries(task_dir) is not None,
        "items": hand_items(task_dir, params, words, duration),
        "timing": "recording" if heard else "estimate",
        "duration": round(duration, 3),
        "title": None if title is None else {
            "start": round(title.start, 3), "end": round(title.end, 3),
            "text": title.text, "tagline": title.tagline,
            "on_black": bool(title.on_black),
        },
        "stats": [
            {"start": round(stat.start, 3), "end": round(stat.end, 3),
             "figure": stat.figure, "caption": stat.caption}
            for stat in direction.stats if stat.end - stat.start >= 0.8
        ],
        # The same numbers the render draws a stat from.
        "stat": {
            "edge": ass_subtitles.STAT_EDGE,
            "rule_from_bottom": ass_subtitles.STAT_RULE_FROM_BOTTOM + (
                ass_subtitles.STAT_LIFT if top_captions else 0),
            "in": ass_subtitles.STAT_IN_SECONDS, "out": ass_subtitles.STAT_OUT_SECONDS,
            "rule": ass_subtitles.STAT_RULE_SECONDS,
            "caption_delay": ass_subtitles.STAT_CAPTION_DELAY,
            "rise": ass_subtitles.STAT_RISE,
        },
        "serif_font": _serif_font(),
        "cards": [
            {"start": round(card.start, 3), "end": round(card.end, 3),
             "title": card.title, "subtitle": card.subtitle}
            for card in cards
        ],
        "hits": [round(at, 3) for at in direction.hits],
        # dB each of them is moved by, in the same order.
        "hit_levels": [direction.hit_gains.get(at, 0.0) for at in direction.hits],
        "level_range": list(LEVEL_RANGE),
        # Sound effects: where each one's point lands and where it starts.
        "effects": _described_effects(direction.effects, direction.effect_cuts),
        # Effects on a moment of the picture, for the preview to draw.
        "fx": [{"start": round(start, 3), "end": round(end, 3), "name": name,
                "strength": strength}
               for start, end, name, strength in direction.fx],
        "score": ({"until": round(direction.score[0], 3),
                   "cuts": [round(at, 3) for at in direction.score[1]]}
                  if direction.score else None),
        "hit_seconds": sound_design.HIT_SECONDS,
        "music_off": _windows(direction.music_off),
        "music": {
            "ramps": _windows(sound_design.ramps(
                direction.music_off, sound_design.MUSIC_GATE["fall"],
                sound_design.MUSIC_GATE["lead"], sound_design.MUSIC_GATE["hold"])),
            "rise": sound_design.MUSIC_GATE["rise"],
            "fall": sound_design.MUSIC_GATE["fall"],
            "floor_db": sound_design.MUSIC_OFF_DB,
        },
        "beds": [
            {
                "kind": kind,
                "windows": _windows(windows),
                "ramps": _windows(sound_design.ramps(
                    windows, sound_design.BED_GATE["fall"],
                    sound_design.BED_GATE["lead"], sound_design.BED_GATE["hold"])),
                "rise": sound_design.BED_GATE["rise"],
                "fall": sound_design.BED_GATE["fall"],
            }
            for kind, windows in sorted(direction.beds.items()) if windows
        ],
        "card_font": font,
        "card_squeeze": squeeze,
        # The design they are drawn in, and the numbers the kids' one uses.
        "design": design,
        "designs": [{"id": name, "label": label}
                    for name, label in ass_subtitles.DESIGNS.items()],
        "kids": {
            "colours": list(ass_subtitles.KIDS_COLOURS),
            "title_colour": ass_subtitles.KIDS_TITLE_COLOUR,
            "title_size": ass_subtitles.KIDS_TITLE_SIZE,
            "two_lines": ass_subtitles.KIDS_TITLE_TWO_LINES,
            "letter": ass_subtitles.KIDS_TITLE_LETTER,
            "stagger": ass_subtitles.KIDS_TITLE_STAGGER,
            "stagger_most": ass_subtitles.KIDS_TITLE_STAGGER_MOST,
        },
        "timelines": [
            {
                "start": round(line.start, 3), "end": round(line.end, 3),
                "first": line.first, "last": line.last,
                "events": [
                    {"at": round(event.at, 3), "date": event.date,
                     "label": event.label, "place": round(event.place, 4)}
                    for event in sorted(line.events, key=lambda event: event.at)
                ],
            }
            for line in direction.timelines
        ],
        # The same numbers the render draws the strip from.
        "timeline": {
            "top": top,
            "holes": _windows(ass_subtitles.timeline_holes(
                title, cards, top, direction.timelines)),
            "edge": ass_subtitles.TIMELINE_EDGE,
            "from_edge": (ass_subtitles.TIMELINE_FROM_TOP if top
                          else ass_subtitles.TIMELINE_FROM_BOTTOM),
            "move": ass_subtitles.TIMELINE_MOVE_SECONDS,
            "label_seconds": ass_subtitles.TIMELINE_LABEL_SECONDS,
            "fade": ass_subtitles.TIMELINE_FADE_SECONDS,
        },
    }


def _described_effects(
    effects: Sequence[Tuple[float, str, float]], cuts: Optional[dict] = None,
) -> List[dict]:
    found = []
    for at, name, level in effects:
        try:
            sound = sound_effects.known(name)
        except sound_effects.SoundEffectError:
            continue
        found.append({
            "at": round(at, 3), "start": round(max(0.0, at - sound["lands"]), 3),
            "seconds": sound["seconds"], "name": name, "label": sound["label"],
            "heard": heard_seconds(sound["seconds"], (cuts or {}).get((at, name), 0.0)),
            "level": level, "gain_db": sound["gain_db"],
        })
    return found


def _windows(windows: Sequence[Tuple[float, float]]) -> List[List[float]]:
    return [[round(float(a), 3), round(float(b), 3)] for a, b in windows]


def write_subtitles(
    params: VideoParams, subtitle_path: str, audio_path: str, output_file: str,
    width: int, height: int, duration: float,
    timed: Optional[Tuple[list, List[ass_subtitles.Word]]] = None,
    direction: Optional[Direction] = None,
) -> str:
    """把要烧进画面的字写成 ASS，返回文件路径；没有要烧的返回空串。

    ``timed`` 是 :func:`narration_words` 已经算好的那一对（不给就在这里算）；
    ``direction`` 是分镜的导演项：片名，和它自己定的标题卡。
    """
    task_dir = os.path.dirname(output_file)
    cues, words = timed or narration_words(params, subtitle_path, audio_path, task_dir)
    mode = str(getattr(params, "subtitle_display_mode", "sentence") or "sentence")
    captions = bool(params.subtitle_enabled) and bool(cues)
    direction = direction or Direction()
    cards = title_cards(
        task_dir, params, words, duration,
        planned=direction.cards if direction.planned else None)
    if (not captions and not cards and direction.title is None
            and not direction.timelines and not direction.stats):
        return ""
    style = subtitle_style(params)
    content = ass_subtitles.build(
        cues if captions else [], width=width, height=height, style=style, mode=mode,
        max_lines=int(getattr(params, "subtitle_max_lines", 0) or 0),
        words=words, title_cards=cards, title=direction.title,
        timelines=direction.timelines, stats=direction.stats,
    )
    target = os.path.splitext(output_file)[0] + ".ass"
    with open(target, "w", encoding="utf-8") as handle:
        handle.write(content)
    return target


def _duration_of(path: str) -> float:
    from app.services import timeline

    return float(timeline.probe_duration(path))


def render(
    video_path: str,
    audio_path: str,
    subtitle_path: str,
    output_file: str,
    params: VideoParams,
    bgm_file_override: Optional[str] = None,
    transition_sound_times: Optional[List[float]] = None,
    transition_sound_names: Optional[List[str]] = None,
) -> bool:
    """出成片。返回值和 ``video.generate_video`` 一样：配乐有没有混成。"""
    look = look_of(params)
    if not look:
        raise FinishError("finishing.render was called for a task with no finish look")
    from app.services import video as video_service

    width, height = VideoAspect(params.video_aspect).to_resolution()
    picture_seconds = _duration_of(video_path)
    # 画面常常比旁白短一点（实测短过 0.8 秒），结尾的淡出又有两秒：最后一句
    # 就被淡掉了。让最后一帧定住，等旁白说完再淡。
    # The picture is often a little shorter than the narration, and the fade
    # out then swallows the last sentence. Hold the last frame until the
    # narrator has finished, then fade.
    from app.services import voice as voice_service

    fade_out = setting("fade_out")
    try:
        voice_seconds = float(voice_service.get_audio_duration(audio_path) or 0.0)
    except Exception:
        voice_seconds = 0.0
    duration = min(
        max(picture_seconds, voice_seconds + (fade_out if fade_out > 0 else 0.3)),
        picture_seconds + _MAX_END_HOLD_SECONDS,
    )
    hold = duration - picture_seconds
    output_dir = os.path.dirname(os.path.abspath(output_file))
    logger.info(f"finishing video: {width} x {height}, look: {look}")
    logger.info(f"  ① video: {video_path}")
    logger.info(f"  ② audio: {audio_path}")
    logger.info(f"  ③ subtitle: {subtitle_path}")
    logger.info(f"  ④ output: {output_file}")

    voice_processing = setting("voice_processing")
    voice_chain = _VOICE_CHAIN if voice_processing else ""
    voice_level = _measure(audio_path, voice_chain)
    voice_gain = (_VOICE_LUFS - voice_level) if math.isfinite(voice_level) else 0.0
    logger.info(
        f"  ⑤ narration: {voice_level:.1f} LUFS, gain {voice_gain:+.1f} dB"
    )

    # 配乐。原来那条路的约定：配乐读不出来不让整条片子失败，返回 False，由
    # 任务那一层给用户一句警告。
    music = _music_file(params, bgm_file_override)
    music_gain: Optional[float] = None
    music_ok = True
    if music:
        try:
            music_level = _measure(music, seconds=120.0)
            if not math.isfinite(music_level):
                raise FinishError("the track is silent")
            volume = max(float(params.bgm_volume or 0.0), 1e-3)
            target = (
                _VOICE_LUFS - _MUSIC_BELOW_VOICE
                + _BGM_VOLUME_SLOPE * 20.0 * math.log10(volume / _REFERENCE_BGM_VOLUME)
            )
            music_gain = target - music_level
            logger.info(
                f"  ⑥ music: {os.path.basename(music)}, {music_level:.1f} LUFS, "
                f"gain {music_gain:+.1f} dB"
            )
        except Exception:
            music_ok = False
            music = ""
            logger.exception(
                f"failed to mix background music: type={params.bgm_type}, file={music}"
            )

    sounds = _cut_sounds(params, transition_sound_times, transition_sound_names)
    inputs = ["-i", audio_path]
    if music:
        # 配乐由提供商生成时已经是整条片子那么长；自己挑的要循环铺满。
        if bgm_file_override is None:
            inputs += ["-stream_loop", "-1"]
        inputs += ["-i", music]
    for sound_file in sounds:
        inputs += ["-i", sound_file]
    # 输入 0 是旁白，有配乐的话 1 是配乐，音效排在它们后面。
    cut_inputs = [
        ((2 if music else 1) + position, times)
        for position, times in enumerate(sounds.values())
    ]

    def temporary(prefix: str, suffix: str) -> str:
        descriptor, name = tempfile.mkstemp(prefix=prefix, suffix=suffix, dir=output_dir)
        os.close(descriptor)
        return name

    mix_file = temporary(".finish-mix-", ".wav")
    temp_output = temporary(".finish-", ".mp4")
    made: List[str] = []
    subtitle_file = ""
    try:
        # 分镜的导演项：先把每一段落到时间上，声音和画面都要用。
        timed = narration_words(
            params, subtitle_path, audio_path, output_dir,
            precise=directs(output_dir, params))
        direction = directed_as_made(output_dir, params, timed[1], duration)
        by_hand = hand_entries(output_dir) is not None
        if direction.planned or by_hand:
            logger.info(
                f"  ⑥ʹ direction {'made in the editor' if by_hand else 'from the scene plan'}: "
                f"{'a title, ' if direction.title else ''}{len(direction.cards)} cards, "
                f"{len(direction.hits)} impacts, music off {len(direction.music_off)} "
                f"times, ambience under "
                f"{sum(len(found) for found in direction.beds.values())} stretches"
            )
        next_input = inputs.count("-i")
        hit_input = None
        if direction.hits:
            made.append(sound_design.write_wav(
                temporary(".finish-hit-", ".wav"), sound_design.hit()))
            inputs += ["-i", made[-1]]
            hit_input = (next_input, direction.hits)
            next_input += 1
        bed_inputs = []
        # Ambience made by hand comes by level: one input for each level of
        # each kind, since an input can only be read once in the graph.
        bed_groups = direction.bed_groups or [
            (kind, 0.0, windows) for kind, windows in direction.beds.items()]
        for kind, level, windows in bed_groups:
            if not windows:
                continue
            made.append(sound_design.write_wav(
                temporary(f".finish-{kind}-", ".wav"), sound_design.bed(kind)))
            inputs += ["-stream_loop", "-1", "-i", made[-1]]
            bed_inputs.append((next_input, windows, level))
            next_input += 1
        effect_inputs = []
        for name in sorted({name for _at, name, _level in direction.effects}):
            try:
                sound = sound_effects.known(name)
            except sound_effects.SoundEffectError as exc:
                logger.warning(f"a sound effect is left out: {exc}")
                continue
            uses = [(at, level) for at, used, level in direction.effects if used == name]
            inputs += ["-i", sound["path"]]
            effect_inputs.append((
                next_input,
                # Its point lands on the moment: it starts that much earlier.
                [max(0.0, at - sound["lands"]) for at, _level in uses],
                [level + sound["gain_db"] for _at, level in uses],
                # 0 where all of it is heard.
                [cut if 0 < cut < sound["seconds"] else 0.0 for cut in (
                    direction.effect_cuts.get((at, name), 0.0) for at, _level in uses)]))
            next_input += 1
        score_input = None
        if direction.score:
            made.append(sound_design.write_wav(
                temporary(".finish-score-", ".wav"),
                cold_open_score.score(*direction.score)))
            inputs += ["-i", made[-1]]
            score_input = (next_input, _VOICE_LUFS - _SCORE_MIX_LUFS, direction.score[0])
            next_input += 1
            logger.info(
                f"  ⑥ʺ a cold-open score up to the title at {direction.score[0]:.1f}s, "
                f"on {len(direction.score[1])} cuts")
        graph = mix_graph(
            duration=duration, voice_gain=voice_gain, music_gain=music_gain,
            cut_sounds=cut_inputs,
            cut_volume=float(params.transition_sound_volume or 0.0),
            voice_processing=voice_processing, ducking=setting("music_ducking"),
            music_off=direction.music_off if music else (),
            hits=hit_input, beds=bed_inputs, score=score_input,
            music_fade_in=_fade_seconds(params, "bgm_fade_in", 0.0),
            music_fade_out=_fade_seconds(params, "bgm_fade_out", 3.0),
            hit_gains=[direction.hit_gains.get(at, 0.0) for at in direction.hits],
            effects=effect_inputs,
        )
        measured = _loudness_report(_run(
            [*inputs, "-filter_complex", graph, "-map", "[mix]", "-c:a", "pcm_s24le",
             mix_file, "-map", "[meter]", "-f", "null", "-"],
            what="mixing the narration and the music",
        ))

        audio_chain: List[str] = []
        target = setting("loudness")
        try:
            mixed_level = float(measured.get("input_i"))
        except (TypeError, ValueError):
            mixed_level = float("-inf")
        if target < 0 and not (math.isfinite(mixed_level) and mixed_level > -70.0):
            # 没有旁白也没有配乐：没有东西可以归一。
            logger.info("  ⑦ mix: silent, loudness is left alone")
        elif target < 0:
            # 第二遍：一个固定的增益，加一个只管峰值的限幅器。不用 loudnorm 的
            # 第二遍——压过的旁白峰值高，它的线性模式推不上去，就会悄悄换成
            # 动态模式，每一记重音之后都在拉音量。
            # A fixed gain and a peak limiter. loudnorm's second pass cannot push
            # a compressed voice this far in its linear mode, and silently falls
            # back to the dynamic one, which rides the level after every impact.
            audio_chain.append(f"volume={_decibels(target - mixed_level)}")
            audio_chain.append("alimiter=limit=-2.5dB:attack=5:release=80:level=false")
            audio_chain.append("aresample=48000")
            logger.info(
                f"  ⑦ mix: {measured['input_i']} LUFS, bringing it to {target:g}"
            )
        if fade_out > 0 and duration > fade_out * 2:
            audio_chain.append(f"afade=t=out:st={duration - fade_out:.3f}:d={fade_out:.2f}")
        audio_chain.append("anull")

        subtitle_file = write_subtitles(
            params, subtitle_path, audio_path, output_file, width, height, duration,
            timed=timed, direction=direction)
        if subtitle_file and not _has_filter("ass"):
            raise FinishError(
                "this ffmpeg was built without libass, so it cannot burn the "
                "subtitles; point [app] ffmpeg_path at a full build"
            )
        picture = picture_filters(
            look=look, duration=duration,
            subtitle_file=os.path.basename(subtitle_file),
            fonts_dir=utils.font_dir() if subtitle_file else "",
            hold=hold,
            effects=direction.fx, size=(width, height), fps=float(video_service.fps),
        )
        final_graph = f"[0:v]{picture}[v];[1:a]{','.join(audio_chain)}[a]"

        def encode(codec: str) -> None:
            quality = (
                ["-preset", setting("preset"), "-crf", str(setting("crf")),
                 "-profile:v", "high"]
                if codec == "libx264" else ["-b:v", "12M"]
            )
            _run(
                ["-i", os.path.abspath(video_path), "-i", mix_file,
                 "-filter_complex", final_graph, "-map", "[v]", "-map", "[a]",
                 "-c:v", codec, *quality, "-r", str(video_service.fps),
                 "-c:a", video_service.audio_codec, "-b:a", video_service.audio_bitrate,
                 "-t", f"{duration:.3f}", "-movflags", "+faststart", temp_output],
                what="rendering the final video", cwd=output_dir,
            )

        codec = video_service._get_effective_video_codec()
        with video_service._stage_heartbeat("final video render"):
            try:
                encode(codec)
            except FinishError as exc:
                if codec == "libx264":
                    raise
                video_service._disable_runtime_video_codec(codec, str(exc)[-300:])
                encode("libx264")
        os.replace(temp_output, output_file)
        temp_output = ""
    finally:
        for leftover in (mix_file, temp_output, *made):
            if leftover and os.path.exists(leftover):
                try:
                    os.remove(leftover)
                except OSError:
                    pass
    return music_ok
