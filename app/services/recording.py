"""A video made over a recording that already exists, not over a narrator.

The recording is somebody speaking — a police interview, an emergency call, a
court hearing — and the script is what they say. No voice records it, so no
voice hands back the time of each line; without those times the pictures are
spread evenly and drift away from the words within seconds.

This module gets the times by listening: the speech model writes down every
word it hears with its start and end, the script's words are laid against
them, and each script line takes the time of its own words. The script keeps
its spelling and its line breaks; only the times come from the recording. Words
the model misheard, or that the script leaves out, cost nothing: a line needs
only some of its words found.

From the command line it is also how a scene plan for such a video is written
and checked::

    python -m app.services.recording <YouTube address> --captions [word ...]
    python -m app.services.recording <YouTube address> "19:36-23:20, 24:02-26:05"
    python -m app.services.recording <recording.mp3>
    python -m app.services.recording <recording.mp3> --plan storage/scene_plans/x.json

The first prints YouTube's captions for the whole video with times (only the
lines holding one of the words, when words are given), to find the parts worth
taking. The second fetches the sound of those parts into ``storage/recordings`` and
prints what is said in it, with times. The last says when each scene of a plan
would be on screen.
"""

from __future__ import annotations

import difflib
import json
import os
import re
import sys
from typing import List, Optional, Sequence, Tuple

from loguru import logger

from app.utils import utils
from app.utils.subtitle_writer import write_subtitle_file

Spoken = Tuple[float, float, str]

# A line nothing was heard of still needs to be on screen for a moment.
_SHORTEST_LINE = 0.3
# Under this share of the script's words found, the script is probably not
# what the recording says.
HEARD_ENOUGH = 0.6


class RecordingError(Exception):
    """The recording could not be listened to. The message is for the user."""


def _key(word: str) -> str:
    return re.sub(r"[\W_]+", "", str(word).lower())


def lines_of(script: str) -> List[str]:
    """The script as its subtitle lines — the same lines a recorded narration
    is divided into, so the timeline counts them the same way."""
    from app.services import voice

    return [
        line for line in utils.split_string_by_punctuations(voice._format_text(script))
        if re.sub(r"[_\W]+", "", line)
    ]


def timed_lines(
    lines: Sequence[str], spoken: Sequence[Spoken], length: float = 0.0,
) -> Tuple[List[Tuple[float, float, str]], float]:
    """``([(start, end, line), ...], share of the script's words heard)``.

    One entry per line, in order, never overlapping. A line whose words were
    not heard at all sits between its neighbours.
    """
    words: List[Tuple[str, int]] = []
    for number, line in enumerate(lines):
        words += [(key, number) for key in map(_key, line.split()) if key]
    heard = [(float(a), float(b), _key(text)) for a, b, text in spoken if _key(text)]
    starts: List[Optional[float]] = [None] * len(lines)
    ends: List[Optional[float]] = [None] * len(lines)
    found = 0
    if words and heard:
        matcher = difflib.SequenceMatcher(
            None, [key for key, _ in words], [key for _, _, key in heard],
            autojunk=False)
        for tag, a0, a1, b0, b1 in matcher.get_opcodes():
            if tag == "delete" or tag == "insert" or a1 == a0 or b1 == b0:
                continue
            if tag == "equal":
                found += a1 - a0
            for at in range(a0, a1):
                # Misheard words stand where they fall in what was heard.
                there = b0 + (at - a0) * (b1 - b0) // (a1 - a0)
                number = words[at][1]
                if starts[number] is None:
                    starts[number] = heard[there][0]
                ends[number] = heard[there][1]
    share = found / len(words) if words else 0.0
    if not length and heard:
        length = heard[-1][1]

    at = 0
    while at < len(lines):
        if starts[at] is not None:
            at += 1
            continue
        until = at
        while until < len(lines) and starts[until] is None:
            until += 1
        begin = ends[at - 1] if at else 0.0
        finish = starts[until] if until < len(lines) else max(length, begin)
        room = max(0.0, finish - begin)
        weights = [max(1, len(lines[one].split())) for one in range(at, until)]
        clock = begin
        for one, weight in zip(range(at, until), weights):
            starts[one] = clock
            clock += room * weight / sum(weights)
            ends[one] = clock
        at = until

    timed = []
    before = 0.0
    for number, line in enumerate(lines):
        start = max(float(starts[number]), before)
        end = max(float(ends[number]), start + _SHORTEST_LINE)
        timed.append((round(start, 3), round(end, 3), line))
        before = end
    return timed, share


def listen(audio_file: str, folder: str) -> List[Spoken]:
    """Every word of the recording with its times. Heard once: the result is
    kept in ``folder`` and read back until the recording changes."""
    from app.services import finishing

    try:
        return finishing.spoken_words(audio_file, folder)
    except finishing.FinishError:
        raise RecordingError(
            "the speech model could not be loaded; check the [whisper] "
            "settings") from None


def time_the_script(
    script: str, audio_file: str, task_dir: str, subtitle_file: str,
) -> bool:
    """Write ``subtitle_file`` with one cue per line of the script, timed
    against the recording. ``False`` when there is nothing to time."""
    lines = lines_of(script)
    if not lines:
        return False
    spoken = listen(audio_file, task_dir)
    if not spoken:
        logger.warning("no speech was heard in the recording")
        return False
    from app.services import voice

    timed, share = timed_lines(lines, spoken, voice.get_audio_duration(audio_file))
    if share < HEARD_ENOUGH:
        logger.warning(
            f"only {share:.0%} of the script's words were heard in the "
            "recording; the script may not be what it says, and the pictures "
            "may not follow the words"
        )
    else:
        logger.info(f"timed {len(timed)} lines against the recording "
                    f"({share:.0%} of the words heard)")
    blocks = [
        utils.text_to_srt(number, line, start, end)
        for number, (start, end, line) in enumerate(timed, start=1)
    ]
    write_subtitle_file(subtitle_file, "\n".join(blocks) + "\n")
    return True


# ---- a narrated video with a recording played inside it

# A breath between the narrator and the recording, either way.
_BETWEEN_PIECES = 0.3


def mixed(plan_scenes) -> bool:
    """Whether some of the plan's scenes are heard from a recording."""
    from app.services import scene_plan

    return bool(scene_plan.recorded(plan_scenes))


def _join(files: Sequence[str], target: str) -> None:
    """The pieces one after another as one mp3, brought to the same loudness:
    a narrator's voice and a police recording are rarely level."""
    import subprocess

    command = [utils.get_ffmpeg_binary(), "-y", "-loglevel", "error"]
    chain = []
    for position, file in enumerate(files):
        command += ["-i", file]
        last = position == len(files) - 1
        chain.append(
            f"[{position}:a]aresample=44100,"
            "aformat=sample_fmts=fltp:channel_layouts=stereo,"
            "loudnorm=I=-16:TP=-1.5:LRA=11,aresample=44100"
            + ("" if last else f",apad=pad_dur={_BETWEEN_PIECES}")
            + f"[a{position}]")
    chain.append("".join(f"[a{position}]" for position in range(len(files)))
                 + f"concat=n={len(files)}:v=0:a=1[out]")
    command += ["-filter_complex", ";".join(chain), "-map", "[out]",
                "-c:a", "libmp3lame", "-b:a", "192k", target]
    try:
        done = subprocess.run(command, capture_output=True, timeout=1800)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise RecordingError(f"the sound could not be put together: {exc}") from None
    if done.returncode != 0 or not os.path.isfile(target) or not os.path.getsize(target):
        detail = (done.stderr or b"").decode("utf-8", "replace").strip()[-300:]
        raise RecordingError(
            f"the sound could not be put together: {detail or 'ffmpeg failed'}")


def narrate_around(plan_scenes: Sequence[dict], speak, folder: str, target: str) -> None:
    """The sound of a plan that is partly narrated and partly a recording:
    the narrator reads its scenes (``speak(script, file) -> bool``), the
    recorded scenes are fetched from YouTube, and the pieces are joined in
    the plan's order into ``target``."""
    from app.services import footage, scene_plan

    pieces = scene_plan.pieces_of(list(plan_scenes))
    files: List[str] = []
    spoken: List[str] = []
    try:
        for number, (taken, scenes) in enumerate(pieces, start=1):
            if taken:
                try:
                    files.append(
                        footage.fetch_sound(taken["url"], taken["parts"], folder))
                except footage.FootageError as exc:
                    raise RecordingError(
                        f"the recording {taken['parts']} could not be fetched: "
                        f"{exc}") from None
                continue
            file = os.path.join(folder, f"narrated-{number}.mp3")
            spoken.append(file)
            if not speak(scene_plan.script_of({"scenes": scenes}), file) \
                    or not os.path.isfile(file):
                raise RecordingError(
                    "the voice could not record the narration; check the "
                    "voice and the connection to it")
            files.append(file)
        logger.info(f"joining {len(files)} pieces of narration and recording")
        _join(files, target)
    finally:
        for file in spoken:
            try:
                os.remove(file)
            except OSError:
                pass


# ---- from the command line: what a recording says, and when

def phrases(spoken: Sequence[Spoken]) -> List[Tuple[float, float, str]]:
    """What was heard, a breath at a time: ``[(start, end, words), ...]``."""
    said: List[Tuple[float, float, str]] = []
    open_words: List[Spoken] = []

    def close() -> None:
        if open_words:
            said.append((open_words[0][0], open_words[-1][1],
                         " ".join(word for _, _, word in open_words)))
            open_words.clear()

    for start, end, word in spoken:
        if open_words and (start - open_words[-1][1] > 0.7 or len(open_words) >= 16):
            close()
        open_words.append((start, end, word))
        if word.rstrip().endswith((".", "?", "!")):
            close()
    close()
    return said


def scene_times(plan_scenes: Sequence[dict], spoken: Sequence[Spoken],
                length: float = 0.0) -> Tuple[List[Tuple[float, float]], float]:
    """When each scene of a plan is on screen: from its first word to the next
    scene's first word."""
    said = [str(scene.get("narration") or "") for scene in plan_scenes]
    timed, share = timed_lines(said, spoken, length)
    finish = max(length, timed[-1][1]) if timed else 0.0
    windows = []
    for number, (start, _, _) in enumerate(timed):
        until = timed[number + 1][0] if number + 1 < len(timed) else finish
        windows.append((start, until))
    return windows, share


def _stamp(seconds: float) -> str:
    return f"{int(seconds // 60)}:{seconds % 60:04.1f}"


def main(arguments: Sequence[str]) -> int:
    from app.services import footage, scene_plan, voice

    plan_file = ""
    rest = list(arguments)
    if "--captions" in rest:
        rest.remove("--captions")
        if not rest:
            print("give the video's address")
            return 2
        try:
            words = footage.captions(rest[0])
        except footage.FootageError as exc:
            print(f"refused: {exc}")
            return 1
        looked_for = [word.lower() for word in rest[1:]]
        line: list = []
        for at, word in words + [(float("inf"), "")]:
            if line and (at - line[0][0] >= 12 or word.startswith(">>")):
                said = " ".join(one for _, one in line)
                if not looked_for or any(key in said.lower() for key in looked_for):
                    print(f"{footage.clock(line[0][0]):>7}  {said}")
                line = []
            line.append((at, word))
        return 0
    if "--plan" in rest:
        at = rest.index("--plan")
        plan_file = rest[at + 1] if at + 1 < len(rest) else ""
        del rest[at:at + 2]
    if not rest or (len(rest) > 2):
        print(__doc__.split("::", 1)[1].split("The first", 1)[0].strip("\n"))
        return 2
    source = rest[0]
    folder = utils.storage_dir("recordings", create=True)
    try:
        if os.path.isfile(source):
            audio = os.path.abspath(source)
        else:
            if len(rest) < 2:
                print("say which parts of the video to take, like "
                      "\"19:36-23:20, 24:02-26:05\"")
                return 2
            audio = footage.fetch_sound(source, rest[1], folder)
        length = voice.get_audio_duration(audio)
        print(f"recording: {audio} ({footage.clock(length)})")
        words_folder = os.path.join(folder, os.path.basename(audio) + ".heard")
        os.makedirs(words_folder, exist_ok=True)
        spoken = listen(audio, words_folder)
    except (footage.FootageError, RecordingError) as exc:
        print(f"refused: {exc}")
        return 1
    if not plan_file:
        for start, _, words in phrases(spoken):
            print(f"{_stamp(start):>7}  {words}")
        return 0
    try:
        with open(plan_file, encoding="utf-8") as handle:
            plan = scene_plan.parse(handle.read())
    except (OSError, scene_plan.ScenePlanError) as exc:
        print(f"refused: {exc}")
        return 1
    scenes = plan["scenes"]
    windows, share = scene_times(scenes, spoken, length)
    for number, ((start, until), scene) in enumerate(zip(windows, scenes), start=1):
        held = until - start
        remark = "  <- long for one picture" if held > 9 else (
            "  <- very short" if held < 1.5 else "")
        print(f"{number:>3}  {_stamp(start):>7}  {held:4.1f}s  "
              f"{str(scene.get('narration') or '')[:70]}{remark}")
    print(f"{share:.0%} of the plan's words were heard in the recording"
          + ("" if share >= HEARD_ENOUGH else
             "; the narration is probably not what the recording says"))
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
