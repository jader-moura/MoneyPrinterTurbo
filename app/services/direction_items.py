"""The direction of a video, made and changed by hand in the editor.

Why
---
A title, a stat, an impact, a stretch with the music out or with wind under
it used to come from one place only: the scene plan the video was made from.
Changing one meant writing a direction file and running a script, and a video
made without a plan could not be directed at all. This lets the editor add
one, move it, stretch it, reword it and take it out, on any video.

Where they are kept
-------------------
In ``direction.json`` in the video's folder (see ``finishing.direct_by_hand``,
which the render and the editor's preview both place it with). Like a title
card, nothing is kept as a number of seconds: each is tied to the words the
narration is saying, plus how far from where they start, so it stays on them
when a line before it is recorded again, a pause is spliced in or the
pictures are moved.

A video directed by its scene plan has no such file. The first change here
writes one from what the plan places, and from then on the file decides.
Title cards have their own file and their own module (``title_cards``); the
dates of a timeline strip stay in the plan.
"""

from __future__ import annotations

import json
import os
import uuid
from typing import Any, List, Optional, Tuple

from loguru import logger

from app.services import direction_preview, finishing, scene_editor, scene_plan
from app.services import moment_effects, sound_design, sound_effects, title_cards

#: How long a new one lasts when the editor does not say.
_NEW_SECONDS = {"title": 3.0, "stat": 4.0, "music_off": 6.0, "ambience": 8.0, "fx": 1.0}
#: The shortest and the longest each may be stretched to. A title or a stat
#: shorter than this is not read; a sound shorter than its own fades is a click.
_SHORTEST = {"title": 1.0, "stat": 1.0, "music_off": 1.0, "ambience": 1.0,
             "fx": moment_effects.SHORTEST}
_LONGEST = {"title": 12.0, "stat": 12.0, "fx": moment_effects.LONGEST}
_SOUNDS = ("impact", "music_off", "ambience", "effect")
#: What each is called when it is spoken of.
_NAMES = {"title": "title", "stat": "stat", "impact": "impact",
          "music_off": "music dropout", "ambience": "ambience",
          "effect": "sound effect", "fx": "effect"}


class DirectionError(scene_editor.SceneError):
    """This cannot be made or changed. Says why."""


class _Video(title_cards.Narration):
    """The words with their times, and the direction as the file has it (or
    would have it, from the scene plan)."""

    error = DirectionError
    adds = "direction"
    one = "direction is"
    thing = "direction"

    def __init__(self, task_id: str) -> None:
        super().__init__(task_id)
        self.path = os.path.join(self.task_dir, finishing._DIRECTION_FILE)
        saved = finishing.hand_entries(self.task_dir)
        if saved is None:
            # What the scene plan places becomes the file's first content.
            saved = finishing.seeded(
                finishing.direct(self.scenes, self.words, self.duration), self.words)
        self.entries: List[dict] = saved

    def pick(self, item_id: Any) -> int:
        for at, entry in enumerate(self.entries):
            if str(entry.get("id")) == str(item_id):
                return at
        raise DirectionError("that is not in this video's direction any more")

    def placed(self, entry: dict) -> Tuple[Optional[float], Optional[float]]:
        """``(start, end)`` of an entry as it is placed now."""
        (_, start, end), = finishing.placed_entries([entry], self.words)
        return start, end

    def tie(self, time: float) -> Tuple[str, float]:
        tied = finishing.anchor(self.words, time)
        if tied is None:
            raise DirectionError(
                "the narration has no words there to tie it to")
        return tied

    def save(self, label: str) -> None:
        title_cards.remember(self.task_id, label)
        partial = f"{self.path}.{os.getpid()}.part"
        with open(partial, "w", encoding="utf-8") as handle:
            json.dump(self.entries, handle, ensure_ascii=False, indent=2)
        os.replace(partial, self.path)


def _seconds(value: Any, what: str) -> float:
    try:
        return float(value)
    except (TypeError, ValueError) as exc:
        raise DirectionError(
            f"{what} must be a number of seconds, got {value!r}") from exc


def _text(value: Any, what: str, most: int, needed: bool) -> str:
    text = " ".join(str(value or "").split())
    if needed and not text:
        raise DirectionError(f"it needs {what}")
    if len(text) > most:
        raise DirectionError(
            f"{what} is {len(text)} characters; the most is {most}")
    return text


def _worded(kind: str, fields: dict, entry: dict) -> None:
    """Writes the words and choices of ``fields`` into ``entry``, checked.
    A field that is ``None`` is left as the entry has it."""
    def given(name: str) -> bool:
        return fields.get(name) is not None

    if kind == "title":
        if given("text") or "text" not in entry:
            entry["text"] = _text(
                fields.get("text"), "the title's text", scene_plan._CARD_TITLE_CHARS, True)
        if given("tagline") or "tagline" not in entry:
            entry["tagline"] = _text(
                fields.get("tagline"), "the tagline", scene_plan._CARD_SUBTITLE_CHARS, False)
        if given("on") or "on" not in entry:
            over = str(fields.get("on") or "picture").strip().lower()
            if over not in ("picture", "black"):
                raise DirectionError(
                    f'a title is on "picture" or on "black", not {over!r}')
            entry["on"] = over
        if given("score") or "score" not in entry:
            entry["score"] = bool(fields.get("score"))
    elif kind == "stat":
        if given("figure") or "figure" not in entry:
            entry["figure"] = _text(
                fields.get("figure"), "the stat's figure", scene_plan._STAT_FIGURE_CHARS, True)
        if given("caption") or "caption" not in entry:
            entry["caption"] = _text(
                fields.get("caption"), "the caption", scene_plan._STAT_CAPTION_CHARS, False)
    if kind == "fx":
        if given("fx") or "fx" not in entry:
            try:
                entry["fx"] = moment_effects.known(fields.get("fx"))
            except moment_effects.EffectError as exc:
                raise DirectionError(str(exc)) from exc
        if given("strength"):
            strength = moment_effects.strength_of(fields.get("strength"))
            if abs(strength - 1.0) < 0.01:
                entry.pop("strength", None)
            else:
                entry["strength"] = round(strength, 2)
    sound_before = entry.get("sound")
    if kind == "effect" and (given("sound") or "sound" not in entry):
        try:
            entry["sound"] = sound_effects.known(str(fields.get("sound") or ""))["name"]
        except sound_effects.SoundEffectError as exc:
            raise DirectionError(
                "choose the sound effect from the list"
                + (f" ({exc})" if fields.get("sound") else "")) from exc
    if kind == "effect":
        # Cut shorter: how many seconds of it are heard. 0, or its whole
        # length and more, is all of it; another sound starts whole again.
        try:
            whole = sound_effects.known(entry["sound"])["seconds"]
        except sound_effects.SoundEffectError:
            whole = float("inf")  # its file was taken away: left as it is
        if given("length"):
            try:
                length = float(fields.get("length"))
            except (TypeError, ValueError) as exc:
                raise DirectionError("the length is a number of seconds") from exc
            if length < 0:
                raise DirectionError(f"the length cannot be under 0, got {length:g}")
            entry["length"] = round(max(finishing.EFFECT_SHORTEST, length), 3)
            if length == 0:
                entry.pop("length")
        elif entry["sound"] != sound_before:
            entry.pop("length", None)
        if entry.get("length", 0) >= whole - 0.01:
            entry.pop("length", None)
    if kind in ("impact", "ambience", "effect") and given("level"):
        try:
            level = float(fields.get("level"))
        except (TypeError, ValueError) as exc:
            raise DirectionError("the level is a number of decibels") from exc
        low, high = finishing.LEVEL_RANGE
        if not low <= level <= high:
            raise DirectionError(
                f"the level is between {low:g} and {high:+g} dB, got {level:g}")
        if abs(level) < 0.05:
            entry.pop("level", None)
        else:
            entry["level"] = round(level, 1)
    if kind == "ambience":
        if given("sound") or "sound" not in entry:
            sound = str(fields.get("sound") or "").strip().lower()
            if sound not in sound_design.BED_RMS_DB:
                raise DirectionError(
                    f"the ambience is one of {', '.join(sorted(sound_design.BED_RMS_DB))}"
                    + (f", not {sound!r}" if sound else ""))
            entry["sound"] = sound


def _timed(video: _Video, kind: str, start: float, end: Optional[float],
           entry: dict) -> None:
    """Ties ``entry`` to the words said at ``start`` (and ``end``), checked."""
    name = _NAMES[kind]
    if start < 0:
        start = 0.0
    if start >= video.duration:
        raise DirectionError(f"the video has ended by then; put the {name} earlier")
    if kind in finishing.HAND_SPANS:
        if end is None:
            end = start + _NEW_SECONDS[kind]
        # A title and a stat leave before the picture fades out at the end.
        last = video.duration - (2.5 if kind in ("title", "stat") else 0.0)
        end = min(end, last, start + _LONGEST.get(kind, video.duration))
        if end - start < _SHORTEST[kind]:
            if last - start < _SHORTEST[kind]:
                raise DirectionError(
                    f"that is too close to the end of the video for a {name}")
            raise DirectionError(
                f"a {name} lasts at least {_SHORTEST[kind]:g} second"
                + ("" if _SHORTEST[kind] == 1 else "s"))
    entry["phrase"], entry["offset"] = video.tie(start)
    if kind in finishing.HAND_SPANS:
        entry["until"], entry["until_offset"] = video.tie(end)


def _allowed(video: _Video, kind: str, skip: Optional[int] = None) -> None:
    if kind not in finishing.HAND_KINDS:
        raise DirectionError(
            f"{kind!r} is not something the direction has; it is one of "
            f"{', '.join(finishing.HAND_KINDS)}")
    if kind in _SOUNDS and not finishing.setting("sound_design"):
        raise DirectionError("sound design is turned off in the finishing settings")
    if kind == "title" and any(
            entry.get("kind") == "title" and at != skip
            for at, entry in enumerate(video.entries)):
        raise DirectionError("this video already has a title; change that one")


def add(task_id: str, kind: Any, time: Any, end: Any = None, **fields: Any) -> dict:
    """A new piece of direction on the words said at ``time`` seconds,
    lasting until ``end`` when it is one that lasts. Returns the direction
    as the editor shows it."""
    kind = str(kind or "").strip().lower()
    with scene_editor._editing(task_id):
        video = _Video(task_id)
        _allowed(video, kind)
        entry: dict = {"id": uuid.uuid4().hex[:8], "kind": kind}
        # What it says first: an effect's own length depends on which it is.
        _worded(kind, fields, entry)
        start = _seconds(time, "the time")
        if kind == "fx" and end is None:
            end = start + moment_effects.EFFECTS[entry["fx"]][2]
        _timed(video, kind, start,
               None if end is None else _seconds(end, "the end"), entry)
        video.entries.append(entry)
        video.save(f"Add {_NAMES[kind]}")
        logger.info(f"added a {_NAMES[kind]} to {task_id} at {float(time):.2f}s")
    return direction_preview.describe(task_id)


def change(task_id: str, item_id: Any, time: Any = None, end: Any = None,
           **fields: Any) -> dict:
    """Reword a piece of direction, and with ``time`` move it or with ``end``
    stretch it. Moving one that lasts keeps how long it lasts."""
    with scene_editor._editing(task_id):
        video = _Video(task_id)
        at = video.pick(item_id)
        entry = dict(video.entries[at])
        kind = str(entry.get("kind") or "")
        _allowed(video, kind, skip=at)
        if time is not None or end is not None:
            start, stop = video.placed(entry)
            if start is None and time is None:
                raise DirectionError(
                    "its words are not in the narration any more; move it "
                    "onto the words it belongs to")
            moved = start if time is None else _seconds(time, "the time")
            if end is not None:
                stop = _seconds(end, "the end")
            elif stop is not None and start is not None:
                stop = moved + (stop - start)
            else:
                stop = None
            _timed(video, kind, moved, stop, entry)
        _worded(kind, fields, entry)
        video.entries[at] = entry
        video.save(f"Edit {_NAMES[kind]}")
        logger.info(f"changed a {_NAMES[kind]} of {task_id}")
    return direction_preview.describe(task_id)


def remove(task_id: str, item_id: Any) -> dict:
    """Take a piece of direction out."""
    with scene_editor._editing(task_id):
        video = _Video(task_id)
        gone = video.entries.pop(video.pick(item_id))
        # An empty file is kept: it says "none", where no file would have the
        # scene plan's direction back.
        video.save(f"Delete {_NAMES.get(str(gone.get('kind')), 'direction')}")
        logger.info(f"removed a {gone.get('kind')} from {task_id}")
    return direction_preview.describe(task_id)
