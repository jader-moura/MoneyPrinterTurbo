"""A stretch of the recorded narration, deleted between two cuts.

Why
---
The editor could take a whole narration line out, and nothing smaller or
larger: not a word said twice, not a breath, not two and a half lines. In any
editor that is two cuts and Delete: cut where the stretch starts, cut where it
ends, choose what is between and delete it.

This is the deleting. The two points are wherever the playhead was, in
seconds of the narration; nothing is recorded again.

The rules
---------
* **Nothing moves.** What is deleted leaves an empty space as long as it was,
  the way a clip deleted from an audio track does: the stretch becomes
  silence, and every line after it is exactly where it was, under the same
  picture. (Taking the time out as well is what "Delete this line" does.)
* **Cut where it was asked.** The points are not moved to the nearest
  silence: the waveform is on the track, and the place was chosen by looking
  at it. Both edges fade for a few milliseconds so they do not click.
* **The words go with the sound.** The captions inside the stretch go; a
  caption cut through loses the words that were in it and ends (or starts)
  at the cut. The times of the words that were heard lose them too, and the
  words go from the script and from the scene that says them, so recording
  the whole narration later does not bring them back.
* **It can be undone.** The recording, the captions and the word times as
  they were are kept in the video's folder with the step (``narration-cuts``),
  and Ctrl+Z puts them back; the step's own scenes and script come back the
  way any step's do.
"""

from __future__ import annotations

import math
import os
import shutil
import uuid
from typing import List, Optional, Tuple

import numpy as np
from loguru import logger

from app.services import (
    edit_history, finishing, narration_pauses as pauses, narration_retake as retake,
    scene_editor, scene_manifest, task_artifacts,
)
from app.services.utils import ass_subtitles
from app.utils import utils

#: Where the recordings of the steps that can be undone are kept.
FOLDER = "narration-cuts"
#: Nothing shorter than this is cut out (seconds): it would not be heard.
SHORTEST = 0.05
#: At least this much of the narration is left (seconds).
LEAST_LEFT = 0.5
#: The step's name on the undo button.
LABEL = "Cut narration"

_META = "kept.json"
_WORDS = "spoken-words.json"


class CutError(scene_editor.SceneError):
    """This stretch cannot be cut out. Says why."""


# ---------------------------------------------------------------------------
# The recording as it was, for undo
# ---------------------------------------------------------------------------
def _folder(task_id: str, kept: str = "") -> str:
    return os.path.join(utils.task_dir(), str(task_id), FOLDER, os.path.basename(str(kept)))


def _files(task_id: str, payload: dict) -> Tuple[str, str]:
    try:
        return (scene_manifest.resolve_task_file(task_id, payload.get("audio_file")),
                scene_manifest.resolve_task_file(task_id, payload.get("subtitle_path")))
    except scene_manifest.SceneError as exc:
        raise CutError(
            f"this video has no narration or no line timing yet: {exc}") from exc


def keep(task_id: str) -> str:
    """Copy the narration as it is now (sound, captions, word times, length)
    beside the video. Returns the name it is kept under."""
    payload = scene_manifest.load_raw(task_id)
    audio, subtitle = _files(task_id, payload)
    kept = uuid.uuid4().hex[:12]
    target = _folder(task_id, kept)
    os.makedirs(target, exist_ok=True)
    # ``copy2`` keeps the file's time, and the word times and the pauses know
    # their recording by its size and time: put back, it is the same recording.
    shutil.copy2(audio, os.path.join(target, "audio" + os.path.splitext(audio)[1]))
    shutil.copy2(subtitle, os.path.join(target, "subtitle" + os.path.splitext(subtitle)[1]))
    words = os.path.join(utils.task_dir(task_id), finishing._SPOKEN_WORDS_FILE)
    heard = os.path.isfile(words)
    if heard:
        shutil.copy2(words, os.path.join(target, _WORDS))
    pauses._write_json(os.path.join(target, _META), {
        "audio_duration": payload.get("audio_duration"), "words": heard,
    })
    return kept


def is_kept(task_id: str, kept: str) -> bool:
    return bool(kept) and os.path.isfile(os.path.join(_folder(task_id, kept), _META))


def _put(source: str, target: str) -> None:
    partial = f"{target}.{os.getpid()}.part"
    shutil.copy2(source, partial)
    os.replace(partial, target)


def restore(task_id: str, kept: str) -> None:
    """Put the narration kept under ``kept`` back in place of the one there."""
    source = _folder(task_id, kept)
    if not is_kept(task_id, kept):
        raise CutError("the recording of that step is no longer kept, so it "
                       "cannot be put back")
    payload = scene_manifest.load_raw(task_id)
    audio, subtitle = _files(task_id, payload)
    meta = pauses._read_json(os.path.join(source, _META)) or {}
    _put(os.path.join(source, "audio" + os.path.splitext(audio)[1]), audio)
    _put(os.path.join(source, "subtitle" + os.path.splitext(subtitle)[1]), subtitle)
    words = os.path.join(utils.task_dir(task_id), finishing._SPOKEN_WORDS_FILE)
    if meta.get("words") and os.path.isfile(os.path.join(source, _WORDS)):
        _put(os.path.join(source, _WORDS), words)
    else:
        try:
            os.remove(words)
        except OSError:
            pass
    if meta.get("audio_duration") is not None:
        task_artifacts.patch_script_data(task_id, audio_duration=meta["audio_duration"])


def discard(task_id: str, kept: str) -> None:
    """Forget one kept recording: the edit it was kept for did not happen."""
    if kept:
        shutil.rmtree(_folder(task_id, kept), ignore_errors=True)


def prune(task_id: str) -> None:
    """Forget the recordings no step of the history points at any more."""
    root = _folder(task_id)
    try:
        names = os.listdir(root)
    except OSError:
        return
    wanted = edit_history.narrations(task_id)
    for name in names:
        if name not in wanted:
            shutil.rmtree(os.path.join(root, name), ignore_errors=True)


# ---------------------------------------------------------------------------
# The words
# ---------------------------------------------------------------------------
def _inside(start: float, end: float, word_start: float, word_end: float) -> bool:
    """Whether most of what is said from ``word_start`` to ``word_end`` is in
    the stretch that goes."""
    length = max(1e-6, float(word_end) - float(word_start))
    shared = min(end, float(word_end)) - max(start, float(word_start))
    return shared > length / 2


def _token_counts(line: str) -> List[int]:
    """How many of the script's tokens each word of a caption is ("3.5" is
    one word and two tokens)."""
    return [
        sum(1 for match in retake._TOKEN.finditer(word)
            if ass_subtitles._key(match.group()))
        for word in ass_subtitles._clean(line).split()
    ]


def _part_span(script: str, lines: List[str], index: int, first: int,
               last: int) -> Optional[Tuple[int, int]]:
    """Where words ``first`` to ``last`` (not included) of line ``index`` are
    in the script: ``(first character, one past the last)``. ``None`` when
    the line is not there. Found the way :func:`narration_retake._span` finds
    the whole line."""
    plain = retake._untagged(script)
    tokens = [(match.start(), match.end(), ass_subtitles._key(match.group()))
              for match in retake._TOKEN.finditer(plain)]
    tokens = [token for token in tokens if token[2]]
    cursor = 0
    for at, line in enumerate(lines[: index + 1]):
        wanted = [key for key in (ass_subtitles._key(m.group())
                                  for m in retake._TOKEN.finditer(str(line or ""))) if key]
        place = None
        if wanted:
            for start in range(cursor, len(tokens) - len(wanted) + 1):
                if all(tokens[start + n][2] == wanted[n] for n in range(len(wanted))):
                    place = start
                    break
        if place is None:
            if at == index:
                return None
            continue
        cursor = place + len(wanted)
        if at == index:
            counts = _token_counts(str(line or ""))
            begin, until = sum(counts[:first]), sum(counts[:last])
            if until <= begin or until > len(wanted):
                return None
            return tokens[place + begin][0], tokens[place + until - 1][1]
    return None


def _without_part(text: str, first: int, last: int) -> str:
    """``text`` with ``[first, last)`` out and the join tidied: no double
    space, and the punctuation that closed the words stays on what is left."""
    head, tail = text[:first].rstrip(" \t"), text[last:]
    if not head or head.endswith("\n"):
        return head + tail.lstrip(" \t")
    if not tail or tail[0] in " \t":
        rest = tail.lstrip(" \t")
        return head + (" " + rest if rest and not rest.startswith("\n") else rest)
    if tail[0] == "\n" or not (tail[0].isalnum() or tail[0] == "_"):
        return head + tail
    return head + " " + tail


def _forget_part(task_id: str, lines: List[str], index: int, first: int,
                 last: int) -> None:
    """Take some of a line's words out of the script and of the scene that
    says them."""
    payload = scene_manifest.load_raw(task_id)
    script = str(payload.get("script") or "")
    span = _part_span(script, lines, index, first, last)
    if span is not None:
        task_artifacts.patch_script_data(task_id, script=_without_part(script, *span))

    with scene_editor._editing(task_id):
        scenes = scene_manifest.load(task_id).get("scenes") or []
        said = [str(scene.get("narration") or "") for scene in scenes]
        span = _part_span("\n".join(said), lines, index, first, last)
        if span is None:
            return
        starts = 0
        for scene, text in zip(scenes, said):
            if starts <= span[0] and span[1] <= starts + len(text):
                scene["narration"] = _without_part(
                    text, span[0] - starts, span[1] - starts).strip()
                with edit_history.paused():
                    scene_manifest.save_scenes(task_id, scenes)
                return
            starts += len(text) + 1


# ---------------------------------------------------------------------------
# Cutting
# ---------------------------------------------------------------------------
def cut(task_id: str, start, end) -> dict:
    """Delete the narration from ``start`` to ``end`` seconds, leaving silence
    as long in its place. Returns ``{"start", "end", "removed", "duration",
    "lines", "words"}``: seconds (``duration`` is the narration's length,
    which does not change), and how many captions and words went."""
    from app.services import scene_video

    scene_editor._require_idle(task_id)
    scene_video.refuse_while_running()
    if not retake._ONE_AT_A_TIME.acquire(blocking=False):
        raise scene_editor.SceneBusyError(
            "a narration line is being recorded or removed; wait for it to finish")
    try:
        return _cut(task_id, start, end)
    except pauses.PauseError as exc:  # the recording could not be read or written
        raise CutError(str(exc)) from exc
    finally:
        retake._ONE_AT_A_TIME.release()


def _cut(task_id: str, start, end) -> dict:
    payload = scene_manifest.load_raw(task_id)
    if not payload:
        raise CutError(f"there is no video {task_id!r}")
    if payload.get("audio_stale"):
        raise CutError(
            "the script was changed and the narration not recorded since, so "
            "the lines no longer match it; re-record the whole narration first")
    try:
        start, end = float(start), float(end)
    except (TypeError, ValueError) as exc:
        raise CutError("the stretch to delete is two numbers of seconds") from exc
    if not (math.isfinite(start) and math.isfinite(end)):
        raise CutError("the stretch to delete is two numbers of seconds")
    audio, subtitle = _files(task_id, payload)
    task_dir = utils.task_dir(task_id)

    rate, channels, kbps = pauses._probe(audio)
    samples = pauses._decode(audio, rate, channels)
    length = len(samples) / rate
    start, end = max(0.0, min(start, end)), min(length, max(start, end))
    if end - start < SHORTEST:
        raise CutError("there is nothing between those two cuts to delete")
    if length - (end - start) < LEAST_LEFT:
        raise CutError("that is the whole narration; a video cannot be left without one")
    first, last = int(round(start * rate)), int(round(end * rate))
    removed = (last - first) / rate

    # Which words go: the times they were heard at when the narration has
    # been listened to, the captions' estimate otherwise.
    cues = finishing.moviepy_subtitles(subtitle)
    heard = finishing._saved_spoken_words(audio, task_dir)
    words = ass_subtitles.words_from_cues(cues)
    if heard:
        words = ass_subtitles.align_spoken_words(words, heard)
    spans = retake._cue_words(cues)

    blocks: List[str] = []
    parts: List[Tuple[int, int, int, int]] = []  # (cue, first word, last, of)
    gone_lines = gone_words = 0
    for at, ((begins, stops), text) in enumerate(cues):
        begins, stops = float(begins), float(stops)
        span = spans[at]
        if span is None:
            if _inside(start, end, begins, stops):
                continue
        else:
            out = [_inside(start, end, word.start, word.end)
                   for word in words[span[0]: span[1] + 1]]
            if any(out):
                low = out.index(True)
                high = len(out) - out[::-1].index(True)
                gone_words += high - low
                parts.append((at, low, high, len(out)))
                if all(out):
                    gone_lines += 1
                    continue
                tokens = str(text).split()
                if len(tokens) == len(out):
                    text = " ".join(tokens[:low] + tokens[high:])
                # The caption is not shown over the silence: it ends where
                # the stretch starts, or starts where it ends.
                if high == len(out):
                    stops = min(stops, max(begins + 0.05, start))
                elif low == 0:
                    begins = max(begins, min(stops - 0.05, end))
        blocks.append(
            f"{len(blocks) + 1}\n{pauses._stamp_of(begins)} --> "
            f"{pauses._stamp_of(max(begins + 0.05, stops))}\n{text}\n")
    if cues and not blocks:
        raise CutError("that would take every line out; a video cannot be left without one")

    # The video as it is goes on the undo stack once the sound is written.
    step = edit_history.snapshot(
        payload, scene_manifest.load(task_id).get("scenes") or [], LABEL, task_id)
    step["narration"] = keep(task_id)

    # Silence as long as what went, so nothing after it moves.
    made = np.clip(np.concatenate([
        retake._faded(samples[:first], rate, start=False, end=first > 0),
        np.zeros((last - first, samples.shape[1]), np.float32),
        retake._faded(samples[last:], rate, start=last < len(samples), end=False),
    ]), -32768, 32767).astype(np.int16)
    try:
        pauses._encode(made, rate, kbps, audio)
    except Exception:
        discard(task_id, step["narration"])
        raise
    edit_history.push(task_id, step)
    prune(task_id)

    if parts or len(blocks) != len(cues):
        partial = f"{subtitle}.{os.getpid()}.part"
        with open(partial, "w", encoding="utf-8", newline="") as handle:
            handle.write("\n".join(blocks))
        os.replace(partial, subtitle)

    if heard:
        # The same words at the same times, without the ones that went. The
        # file is written again either way: it knows its recording by the
        # sound file's size and time, and that file is new.
        pauses._write_json(
            os.path.join(task_dir, finishing._SPOKEN_WORDS_FILE),
            {"audio": pauses._stamp(audio), "words": [
                list(word) for word in heard
                if not _inside(start, end, float(word[0]), float(word[1]))]})

    # From the last line to the first: taking words out of the script moves
    # everything after them, and each line is looked for after the one before.
    lines = [str(cue[1] or "") for cue in cues]
    for at, low, high, count in reversed(parts):
        try:
            if low == 0 and high == count:
                retake._forget(task_id, lines, at)
            else:
                _forget_part(task_id, lines, at, low, high)
        except Exception as exc:  # the sound is already right; the text is a courtesy
            logger.warning(f"words of line {at + 1} are out of the recording but "
                           f"could not be taken out of the script: {exc}")

    logger.info(f"narration of {task_id} deleted from {start:.2f}s to {end:.2f}s: "
                f"{removed:.2f}s of silence in its place, still {length:.2f}s")
    return {"start": round(start, 3), "end": round(end, 3),
            "removed": round(removed, 3), "duration": round(length, 3),
            "lines": gone_lines, "words": gone_words}
