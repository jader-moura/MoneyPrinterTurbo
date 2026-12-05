"""A video of the user's own, played between two scenes with its own sound.

Why
---
A user uploads a short video (the channel's opening, a jingle, a clip filmed
somewhere else) and wants it in the video as it is: its own picture and its
own sound, between two scenes, before the first or after the last. A scene
cannot do that: a scene's clip is muted and plays under the narration, which
never stops.

How
---
*   The file is uploaded to the video it is for, and kept in that task's
    folder (``<task>/media``). There is no library and nothing to set up.
*   To the user it is a clip of its own on the timeline: added, dragged to
    another cut and removed on its own (``place``). It is *kept* on the scene
    next to its cut, ``scene["media"] = {"file": "<name>", "at": "before"}``,
    so that it stays at that cut when scenes are reordered and is undone with
    everything else; when that scene is deleted the clip is handed to the
    scene on the other side (``scene_editor._keep_media``).
*   It is put in after the video is rendered (``insert``), by cutting the
    finished file at that scene's first frame and playing the clip there.
    Both renderers therefore get it the same way, and nothing they add (the
    grade, the subtitles, the music) is put on the clip: while it plays, the
    narration and the music wait, and carry on after it from where they were.

The video gets longer by the length of the clip. The editor draws it as a
block of that length on the pictures' track, with everything after it moved
along, and its preview plays it there.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
from collections.abc import Mapping
from typing import Any, List, Optional, Sequence, Tuple

from loguru import logger

from app.services import edit_history, scene_editor, scene_manifest
from app.utils import utils

#: The key a scene keeps its clip under.
KEY = "media"
#: What a media clip may be.
EXTENSIONS = (".mp4", ".mov", ".webm", ".mkv", ".m4v")
LONGEST_SECONDS = 600.0
MAX_UPLOAD_BYTES = 500 * 1024 * 1024
#: How long the video's own sound takes to leave before the clip, and to come
#: back after it. Coming back is only long enough not to click: the narration
#: starts again on a word, which a slower fade would soften.
_FADE_OUT_SECONDS = 0.25
_FADE_IN_SECONDS = 0.04
#: A cut the renderer made this close to where the scene is planned to start
#: is that scene's cut.
_SNAP_SECONDS = 0.35
#: The clip is played as loud as the video around it, within this.
_MOST_GAIN_DB = 12.0
_AUDIO = "aformat=sample_fmts=fltp:sample_rates=48000:channel_layouts=stereo"


class MediaClipError(scene_editor.SceneError):
    """This cannot be a media clip, or cannot be put there. Says why."""


def folder(task_id: str, create: bool = True) -> str:
    path = os.path.join(utils.task_dir(task_id), "media")
    if create:
        os.makedirs(path, exist_ok=True)
    return path


def _clean_name(filename: Any) -> str:
    stem, suffix = os.path.splitext(os.path.basename(str(filename or "").replace("\\", "/")))
    suffix = suffix.lower()
    if suffix not in EXTENSIONS:
        raise MediaClipError(
            f"this takes a video file ({', '.join(EXTENSIONS)}), not {suffix or 'that'!r}")
    stem = re.sub(r"[^\w.-]+", "-", stem, flags=re.UNICODE)
    stem = re.sub(r"[-_.]*-[-_.]*", "-", stem).strip("-_.")[:80]
    return (stem or "clip") + suffix


def _probe(path: str) -> dict:
    """``{"seconds", "width", "height", "fps", "audio"}`` of a video file, read
    from what ffmpeg says about it (ffprobe is not always installed with it)."""
    result = subprocess.run(
        [utils.get_ffmpeg_binary(), "-hide_banner", "-nostdin", "-i", path],
        capture_output=True, text=True, encoding="utf-8", errors="replace", check=False,
    )
    said = result.stderr or ""
    found: dict = {"seconds": 0.0, "width": 0, "height": 0, "fps": 0.0, "audio": False}
    length = re.search(r"Duration:\s*(\d+):(\d+):(\d+(?:\.\d+)?)", said)
    if length:
        found["seconds"] = (
            int(length.group(1)) * 3600 + int(length.group(2)) * 60 + float(length.group(3)))
    for line in said.splitlines():
        if not re.search(r"Stream #\d+:\d+", line):
            continue
        if " Video:" in line and not found["width"] and "attached pic" not in line:
            size = re.search(r"[, ](\d{2,5})x(\d{2,5})[\s,\[]", line)
            if size:
                found["width"], found["height"] = int(size.group(1)), int(size.group(2))
            rate = re.search(r"(\d+(?:\.\d+)?)\s*fps", line)
            if rate:
                found["fps"] = float(rate.group(1))
        elif " Audio:" in line:
            found["audio"] = True
    return found


def _checked_file(path: str) -> dict:
    about = _probe(path)
    if not about["width"] or about["seconds"] <= 0:
        raise MediaClipError(
            f"{os.path.basename(path)} is not a video this ffmpeg can read")
    if about["seconds"] > LONGEST_SECONDS:
        raise MediaClipError(
            f"{os.path.basename(path)} is {about['seconds']:.0f} seconds long; a "
            f"clip put between scenes is at most {LONGEST_SECONDS:.0f}")
    return about


def keep(task_id: str, source: str, filename: str = "") -> str:
    """Copies a video file into the task's folder and returns the name it has
    there. A file that is already there under that name is not copied again."""
    if not source or not os.path.isfile(source):
        raise MediaClipError(f"there is no file at {source}")
    name = _clean_name(filename or source)
    if os.path.getsize(source) > MAX_UPLOAD_BYTES:
        raise MediaClipError("the video is too big (500 MB at most)")
    _checked_file(source)
    kept = folder(task_id)
    stem, suffix = os.path.splitext(name)
    for attempt in range(1, 100):
        name = f"{stem}{suffix}" if attempt == 1 else f"{stem}-{attempt}{suffix}"
        target = os.path.join(kept, name)
        if not os.path.exists(target):
            partial = f"{target}.{os.getpid()}.part"
            try:
                shutil.copyfile(source, partial)
                os.replace(partial, target)
            except OSError as exc:
                raise MediaClipError(f"the video could not be stored: {exc}") from exc
            finally:
                if os.path.exists(partial):
                    os.remove(partial)
            logger.info(f"kept the media clip {name} for task {task_id}")
            return name
        if os.path.getsize(target) == os.path.getsize(source):
            return name
    raise MediaClipError("too many files with that name")


def keep_upload(task_id: str, filename: str, stream: Any) -> str:
    """The same, for a file sent from the editor."""
    name = _clean_name(filename)
    staged = os.path.join(
        folder(task_id), f".upload-{os.getpid()}-{os.urandom(4).hex()}{os.path.splitext(name)[1]}")
    try:
        written = 0
        with open(staged, "wb") as handle:
            while True:
                chunk = stream.read(1024 * 1024)
                if not chunk:
                    break
                written += len(chunk)
                if written > MAX_UPLOAD_BYTES:
                    raise MediaClipError("the video is too big (500 MB at most)")
                handle.write(chunk)
        return keep(task_id, staged, name)
    finally:
        if os.path.exists(staged):
            os.remove(staged)


def path_of(task_id: str, name: Any) -> str:
    """Where the task keeps ``name``. Only a name of its folder: the value
    comes from a request or a manifest, and is joined into a path."""
    wanted = str(name or "").strip()
    if not wanted or wanted != os.path.basename(wanted.replace("\\", "/")) or wanted.startswith("."):
        raise MediaClipError(f"{wanted!r} is not the name of a video of this task")
    path = os.path.join(folder(task_id, create=False), wanted)
    if not os.path.isfile(path):
        raise MediaClipError(f"the video {wanted} is not in this task's folder any more")
    return path


def listed(task_id: str) -> List[dict]:
    """The clips the scenes of the task keep, with their lengths, as the
    editor draws them."""
    found = []
    seen = set()
    for scene in scene_manifest.load(task_id).get("scenes") or []:
        name = (scene.get(KEY) or {}).get("file")
        if not name or name in seen:
            continue
        seen.add(name)
        try:
            seconds = round(_probe(path_of(task_id, name))["seconds"], 2)
        except (MediaClipError, OSError):
            seconds = 0.0
        found.append({"file": name, "seconds": seconds})
    return found


def _is_path(value: str) -> bool:
    return os.path.isabs(value) or "/" in value or "\\" in value


def checked(value: Any) -> Optional[dict]:
    """What a plan or a request wrote, as ``{"file", "at"}``, or ``None`` for
    no clip. ``value`` is the path of a video file (or the name of one the
    task already keeps), the same with ``@after``, or ``{"file": ..., "at":
    "before" | "after"}``. A path is checked here, and copied only when it is
    put on a scene."""
    if value in (None, "", False):
        return None
    where = ""
    if isinstance(value, Mapping):
        name = str(value.get("file") or value.get("path") or "").strip()
        where = str(value.get("at") or "").strip().lower()
        if not name and not where:
            return None
    else:
        name = str(value).strip()
        head, mark, tail = name.rpartition("@")
        if mark and tail.strip().lower() in ("before", "after", "start", "end"):
            name, where = head.strip(), tail.strip().lower()
    name = name.strip('"')
    where = {"": "before", "start": "before", "end": "after"}.get(where, where)
    if where not in ("before", "after"):
        raise MediaClipError(
            f'a media clip plays "before" its scene or "after" it, not {where!r}')
    if not name:
        raise MediaClipError("say which video file: give its full path")
    if _is_path(name):
        name = os.path.abspath(os.path.expanduser(name))
        if not os.path.isfile(name):
            raise MediaClipError(f"there is no file at {name}")
        _clean_name(name)
        _checked_file(name)
    return {"file": name, "at": where}


def _kept(task_id: str, file: Any) -> str:
    """The name in the task's folder of what ``file`` says: a path is copied
    in, a name has to be there already."""
    wanted = str(file or "").strip()
    if _is_path(wanted):
        return keep(task_id, wanted)
    path_of(task_id, wanted)
    return wanted


def put(task_id: str, index: Any, value: Any) -> dict:
    """Put a clip on a scene, change it, or with nothing take it off."""
    scene_editor._require_idle(task_id)
    wanted = checked(value)
    with scene_editor._editing(task_id):
        scenes = scene_editor._scenes_or_fail(task_id)
        scene = scenes[scene_editor._scene_at(scenes, index)]
        if wanted:
            scene[KEY] = {"file": _kept(task_id, wanted["file"]), "at": wanted["at"]}
        else:
            scene.pop(KEY, None)
        with edit_history.labelled("Media clip" if wanted else "Remove media clip"):
            scene_manifest.save_scenes(task_id, scenes)
        return scene


def place(task_id: str, file: Any, slot: Any, source: Any = None) -> list:
    """Put a clip at a cut of the timeline, as the editor does when one is
    added or dragged: ``slot`` scenes play before it (0 is the start of the
    video, the number of scenes is the end of it). ``source`` is the index of
    the scene that keeps the clip being moved; without it a new one is added.
    One step to undo. Returns the scenes."""
    scene_editor._require_idle(task_id)
    with scene_editor._editing(task_id):
        scenes = scene_editor._scenes_or_fail(task_id)
        try:
            slot = max(0, min(len(scenes), int(slot)))
        except (TypeError, ValueError):
            raise MediaClipError(f"{slot!r} is not a place on the timeline") from None
        moving = None
        if source is not None:
            moving = scenes[scene_editor._scene_at(scenes, source)].pop(KEY, None)
            if not moving:
                raise MediaClipError("there is no clip there to move")
        name = _kept(task_id, file) if str(file or "").strip() or not moving else moving["file"]
        # The clip is kept on a scene next to its cut: the one after it, or
        # the one before when that one already keeps a clip.
        choices = []
        if slot < len(scenes):
            choices.append((slot, "before"))
        if slot > 0:
            choices.append((slot - 1, "after"))
        for position, where in choices:
            if not scenes[position].get(KEY):
                scenes[position][KEY] = {"file": name, "at": where}
                break
        else:
            raise MediaClipError("there is already a clip at that cut; move it or remove it first")
        with edit_history.labelled("Move media clip" if moving else "Add media clip"):
            scene_manifest.save_scenes(task_id, scenes)
        return scene_manifest.load(task_id)["scenes"]


def place_planned(task_id: str, planned: list) -> int:
    """The clips the scene plan wrote, put on their scenes. Returns how many.
    One whose file cannot be used is left out, and said in the log: a video
    is not lost for it."""
    wanted = {
        position: (scene.get("direction") or {}).get(KEY)
        for position, scene in enumerate(planned or []) if isinstance(scene, dict)
    }
    wanted = {position: one for position, one in wanted.items() if one}
    if not wanted:
        return 0
    with scene_editor._editing(task_id):
        scenes = scene_editor._scenes_or_fail(task_id)
        placed = 0
        for position, one in wanted.items():
            if position >= len(scenes):
                continue
            try:
                scenes[position][KEY] = {
                    "file": _kept(task_id, one.get("file")), "at": one.get("at")}
                placed += 1
            except MediaClipError as exc:
                logger.warning(f"the media clip of scene {position + 1} was left out: {exc}")
        # The program's doing, not an edit of the user's to undo.
        with edit_history.automatic():
            scene_manifest.save_scenes(task_id, scenes)
        return placed


def check_for_render(task_id: str) -> None:
    """Before a render is queued: every clip of the video is still in the
    task's folder. Found now, it is one sentence; found after the render, it
    is a video without its clip."""
    for scene in scene_manifest.load(task_id).get("scenes") or []:
        one = scene.get(KEY)
        if one:
            path_of(task_id, one.get("file"))


def cuts(task_id: str, params: Any = None) -> List[Tuple[float, str]]:
    """``(seconds into the video, file)`` for each media clip, in order. The
    first frame of the video is 0 and the end of it is infinity: the render
    may hold the last picture longer than the timeline says."""
    manifest = scene_manifest.load(task_id)
    scenes = manifest.get("scenes") or []
    if not any(scene.get(KEY) for scene in scenes):
        return []
    windows = scene_editor.planned_windows(task_id, manifest, params)
    found = []
    for position, scene in enumerate(scenes):
        one = scene.get(KEY)
        window = windows[position] if position < len(windows) else None
        if not one or not window:
            continue
        after = one.get("at") == "after"
        if after and position == len(scenes) - 1:
            at = float("inf")
        elif not after and position == 0:
            at = 0.0
        else:
            at = float(window["end" if after else "start"])
        found.append((at, path_of(task_id, one.get("file"))))
    return sorted(found, key=lambda item: item[0])


def _graph(main: dict, clips: Sequence[Tuple[float, dict, float]]) -> Tuple[str, int]:
    """The filter graph that plays each of ``clips`` (``(at, about, gain)``,
    input 1 onwards) inside the video (input 0)."""
    width, height, fps = main["width"], main["height"], main["fps"]
    picture = f"fps={fps:g},scale={width}:{height},setsar=1,format=yuv420p"
    parts: List[tuple] = []
    at = 0.0
    for number, (time, _, _) in enumerate(clips):
        if time - at > 0.02:
            parts.append(("video", at, time))
        parts.append(("clip", number))
        at = max(at, time)
    if main["seconds"] - at > 0.02:
        parts.append(("video", at, main["seconds"]))

    pieces = [part for part in parts if part[0] == "video"]
    chains = []
    if pieces:
        chains.append("[0:v]" + (f"split={len(pieces)}" if len(pieces) > 1 else "null")
                      + "".join(f"[mv{n}]" for n in range(len(pieces))))
        if main["audio"]:
            chains.append("[0:a]" + (f"asplit={len(pieces)}" if len(pieces) > 1 else "anull")
                          + "".join(f"[ma{n}]" for n in range(len(pieces))))
    joined = ""
    piece = 0
    for position, part in enumerate(parts):
        if part[0] == "video":
            _, start, end = part
            length = end - start
            chains.append(
                f"[mv{piece}]trim=start={start:.3f}:end={end:.3f},setpts=PTS-STARTPTS,"
                f"{picture}[v{position}]")
            sound = [_AUDIO]
            if position and parts[position - 1][0] == "clip":
                sound.append(f"afade=t=in:st=0:d={_FADE_IN_SECONDS}")
            if position + 1 < len(parts) and length > _FADE_OUT_SECONDS:
                sound.append(
                    f"afade=t=out:st={length - _FADE_OUT_SECONDS:.3f}:d={_FADE_OUT_SECONDS}")
            if main["audio"]:
                chains.append(
                    f"[ma{piece}]atrim=start={start:.3f}:end={end:.3f},"
                    f"asetpts=PTS-STARTPTS,{','.join(sound)}[a{position}]")
            else:
                chains.append(
                    f"anullsrc=r=48000:cl=stereo,atrim=0:{length:.3f},{_AUDIO}[a{position}]")
            piece += 1
        else:
            number = part[1]
            _, about, gain = clips[number]
            source = number + 1
            chains.append(
                f"[{source}:v]scale={width}:{height}:force_original_aspect_ratio=decrease,"
                f"pad={width}:{height}:(ow-iw)/2:(oh-ih)/2,setpts=PTS-STARTPTS,"
                f"{picture}[v{position}]")
            if about["audio"]:
                chains.append(
                    f"[{source}:a]asetpts=PTS-STARTPTS,{_AUDIO},"
                    f"volume={gain:.2f}dB[a{position}]")
            else:
                chains.append(
                    f"anullsrc=r=48000:cl=stereo,atrim=0:{about['seconds']:.3f},"
                    f"{_AUDIO}[a{position}]")
        joined += f"[v{position}][a{position}]"
    chains.append(f"{joined}concat=n={len(parts)}:v=1:a=1[v][a]")
    return ";".join(chains), len(parts)


def insert(video_file: str, wanted: Sequence[Tuple[float, str]],
           made_cuts: Optional[Sequence[float]] = None) -> float:
    """Plays each media clip of ``wanted`` (``(seconds, file)``) inside the
    finished ``video_file``, in place. ``made_cuts`` are the cuts the renderer
    made, which a time is moved onto when it is next to one. Returns how many
    seconds longer the video now is."""
    # Here and not at the top: ``finishing`` and ``video`` bring in the whole
    # renderer, which placing a media clip on a scene has no use for.
    from app.services import finishing
    from app.services import video as video_service

    if not wanted:
        return 0.0
    main = _probe(video_file)
    if not main["width"] or main["seconds"] <= 0:
        raise MediaClipError(
            f"{os.path.basename(video_file)} could not be read to put the clip in")
    main["fps"] = main["fps"] or float(video_service.fps)

    def loudness(path: str) -> float:
        try:
            return finishing._measure(path)
        except (finishing.FinishError, ValueError):
            return float("-inf")

    around = loudness(video_file) if main["audio"] else float("-inf")
    clips = []
    for time, path in sorted(wanted, key=lambda item: item[0]):
        near = min(made_cuts or [], key=lambda cut: abs(cut - time), default=None)
        if near is not None and abs(near - time) <= _SNAP_SECONDS:
            time = float(near)
        time = min(max(time, 0.0), main["seconds"])
        if time < 0.05:
            time = 0.0
        elif time > main["seconds"] - 0.05:
            time = main["seconds"]
        about = _checked_file(path)
        gain = 0.0
        own = loudness(path) if about["audio"] else float("-inf")
        if around > -70 and own > -70:
            gain = max(-_MOST_GAIN_DB, min(_MOST_GAIN_DB, around - own))
        clips.append((time, about, gain, path))

    graph, _ = _graph(main, [(time, about, gain) for time, about, gain, _ in clips])
    temp = f"{video_file}.media.mp4"
    inputs: List[str] = ["-i", os.path.abspath(video_file)]
    for _, _, _, path in clips:
        inputs += ["-i", path]

    def encode(codec: str) -> None:
        quality = (
            ["-preset", finishing.setting("preset"), "-crf", str(finishing.setting("crf")),
             "-profile:v", "high"]
            if codec == "libx264" else ["-b:v", "12M"]
        )
        finishing._run(
            [*inputs, "-filter_complex", graph, "-map", "[v]", "-map", "[a]",
             "-c:v", codec, *quality, "-c:a", video_service.audio_codec,
             "-b:a", video_service.audio_bitrate, "-movflags", "+faststart", temp],
            what="putting the clip into the video",
        )

    codec = video_service._get_effective_video_codec()
    try:
        with video_service._stage_heartbeat("media"):
            try:
                encode(codec)
            except finishing.FinishError as exc:
                if codec == "libx264":
                    raise
                video_service._disable_runtime_video_codec(codec, str(exc)[-300:])
                encode("libx264")
        os.replace(temp, video_file)
    except finishing.FinishError as exc:
        raise MediaClipError(str(exc)) from exc
    finally:
        if os.path.exists(temp):
            try:
                os.remove(temp)
            except OSError:
                pass
    added = sum(about["seconds"] for _, about, _, _ in clips)
    logger.info(
        f"put {len(clips)} media clip{'' if len(clips) == 1 else 's'} into "
        f"{os.path.basename(video_file)} at "
        f"{', '.join(f'{time:.2f}s' for time, _, _, _ in clips)} (+{added:.1f}s)")
    return added


def insert_for_task(task_id: str, video_file: str, params: Any = None,
                    made_cuts: Optional[Sequence[float]] = None) -> float:
    """What the pipeline calls once a video's file is finished."""
    wanted = cuts(task_id, params)
    return insert(video_file, wanted, made_cuts) if wanted else 0.0
