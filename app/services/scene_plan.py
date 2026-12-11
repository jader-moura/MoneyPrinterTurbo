"""在外面写好的分镜：每一段念什么、画什么、哪几段照着照片画。

平常这三件事是这里的模型做的：把脚本断成一段一段、给每一段写提示词、挑出
点了真人真地名的那几段去找照片。分镜就是把这三件事的**结果**直接给进来——
比如让 Claude Code 照着 ``.claude/skills/scene-plan`` 写一份——这里只管照着
念、照着画，不再问模型。

A scene plan written outside the app: what each scene says, what it shows, and
which scenes are drawn from a real photo. Normally the app's own model does
those three things; a plan hands in their result, and the app narrates and
draws from it without asking a model.

格式 / Format::

    {
      "subject": "The Green River Killer",
      "scenes": [
        {"narration": "One or two spoken sentences.",
         "prompt": "What the picture shows, written to stand alone.",
         "image": "text"},
        {"narration": "...", "prompt": "...",
         "image": "photo", "photo_kind": "person",
         "photo_name": "Gary Ridgway",
         "photo_search": "Gary Ridgway 2001 arrest"}
      ]
    }

一句话可以配几张图：前一段的 ``narration`` 不写句末标点，就是这句话还没念
完，下一段接着念。配音和字幕里它还是一句话，只是画面换了一张。

One sentence may take several pictures. A scene whose ``narration`` stops
without closing punctuation is the first part of a sentence the next scene
finishes; it is recorded and subtitled as one sentence::

    {"narration": "and it took nearly four decades for them", "prompt": "..."},
    {"narration": "to learn what had become of her.", "prompt": "..."}

分镜还可以带"导演"的那几样（都可以不写）：片名打在哪一段上、哪几段出标题
卡、哪一句后面停一下、哪一句上落一记重音、哪几段不要配乐、哪几段垫环境声。
停顿是配音时真的停；其余几样由成片精修（``finishing.py``）照着做。

A plan may also direct the edit; every item is optional::

    {
      "title": {"text": "John Wayne Gacy",
                "tagline": "The house on Summerdale Avenue", "scene": 12},
      "scenes": [
        {"narration": "He starts to dig.", "prompt": "...",
         "pause_after": 1.0,            # silence after this line, in seconds
         "impact": "end",               # a low hit: "start" or "end" of the line
         "music": "off",                # no music under this scene
         "ambience": "room",            # "wind" or "room" under this scene
         "card": {"title": "December 1978", "subtitle": "West Summerdale Avenue"},
         "timeline": {"date": "Dec 1978", "label": "The search of the house"}}
      ]
    }

The pause is recorded into the narration; the rest is carried out by the
finishing pass (``finishing.py``), so it needs a Finish look to be set.

``timeline`` puts a date on a strip that stays on screen: an axis from the
first date to the last, with a marker that moves to each event as its scene
is spoken. The strip stays up from one event to the next, through the scenes
between them, until the end of a scene marked ``"timeline": "end"`` (or of the
last event's scene when none is).

``timeline`` 是一条留在画面上的时间轴：从第一个日期到最后一个，念到哪件事，
标记就挪到哪儿。它从一件事留到下一件事，直到写了 ``"timeline": "end"`` 的那
一段念完（没有写的话，到最后一件事那一段念完）。

A plan may name its **cast**: the people, places and things that come back in
several scenes, so they look the same every time (``app/services/cast.py``).
Each gets a picture the user approves before anything is drawn, and each
scene says which of them its picture shows (at most three): by naming them
in its prompt (``@maria``), or in a ``"cast"`` list, or both::

    {
      "cast": [
        {"id": "maria", "kind": "character", "name": "Maria",
         "look": "a woman in her thirties, short black bob, green raincoat"},
        {"id": "farmhouse", "kind": "place", "name": "the farmhouse",
         "look": "a white two-storey 1950s farmhouse, red tin roof, porch"}
      ],
      "scenes": [
        {"narration": "...", "prompt": "@maria on the porch of @farmhouse"},
        {"narration": "...", "prompt": "...", "cast": ["maria", "farmhouse"]}
      ]
    }
"""

from __future__ import annotations

import json
import math
import re
import os
from typing import Any, List, Optional, Tuple

from app.services import locator_map
from app.utils import utils

#: 一份分镜最多多少段。一段四五秒，这已经是半个多小时的片子。
MAX_SCENES = 600
#: 照着照片画的那几段，照片上是什么。
PHOTO_KINDS = ("person", "place", "thing")
#: 分镜点了名的段在"值不值得找照片"上的分数：满分，一定挑中。
PHOTO_SCORE = 10

_IMAGE_TEXT = ("", "text", "text-to-image", "text2img", "txt2img", "t2i")
_IMAGE_PHOTO = ("photo", "image", "image-to-image", "img2img", "i2i")

#: 垫在画面底下的环境声有哪几种（``sound_design.py`` 里合成）。
AMBIENCES = ("wind", "room")
#: 一句后面最多停多久（秒）。再长就不是停顿，是出了故障。
MAX_PAUSE_SECONDS = 4.0
MIN_PAUSE_SECONDS = 0.2
_CARD_TITLE_CHARS = 40
_CARD_SUBTITLE_CHARS = 60
_STAT_FIGURE_CHARS = 16
_STAT_CAPTION_CHARS = 48
_TIMELINE_DATE_CHARS = 14
_TIMELINE_LABEL_CHARS = 36
#: What a member of the cast can be (``cast.KINDS``).
CAST_KINDS = ("character", "place", "thing")
#: The most members a cast has (``cast.MOST_MEMBERS``).
MOST_CAST = 12
#: The most members one scene shows: the picture is drawn with one reference
#: picture for each, and the model takes three.
MOST_CAST_PER_SCENE = 3
_CAST_NAME_CHARS = 60
_CAST_LOOK_CHARS = 700
#: A member's id: it goes into file names and addresses. Any word will do,
#: "all" or "find" included: the routes under ``/cast`` differ from a
#: member's own by method or by length, never by the id alone.
_CAST_ID = re.compile(r"[a-z0-9][a-z0-9-]{0,39}")


class ScenePlanError(ValueError):
    """分镜读不懂，或者哪一段缺东西。说清楚是第几段、缺什么。"""


def _cast_list(raw: Any) -> List[dict]:
    """The plan's ``cast``: ``[{"id", "kind", "name", "look"}]``, checked."""
    if raw in (None, []):
        return []
    if not isinstance(raw, list):
        raise ScenePlanError(
            '"cast" is a list of the people, places and things that come back')
    if len(raw) > MOST_CAST:
        raise ScenePlanError(
            f"the cast has {len(raw)} members; the most is {MOST_CAST}")
    found: List[dict] = []
    for number, entry in enumerate(raw, start=1):
        if not isinstance(entry, dict):
            raise ScenePlanError(f"cast member {number} is not an object")
        member_id = str(entry.get("id") or "").strip().lower()
        if not _CAST_ID.fullmatch(member_id):
            raise ScenePlanError(
                f"cast member {number}: the id {entry.get('id')!r} must be short, "
                'lower-case letters, digits and hyphens, like "maria"')
        if any(one["id"] == member_id for one in found):
            raise ScenePlanError(
                f"cast member {number}: the id {member_id!r} is used twice")
        kind = _words(entry.get("kind") or "character").lower()
        if kind not in CAST_KINDS:
            raise ScenePlanError(
                f"cast member {number}: kind is {kind!r}; it is one of "
                f"{', '.join(CAST_KINDS)}")
        name = _words(entry.get("name"))[:_CAST_NAME_CHARS].strip()
        look = _words(entry.get("look") or entry.get("description"))[:_CAST_LOOK_CHARS].strip()
        if not name or not look:
            raise ScenePlanError(
                f"cast member {number} ({member_id}) needs a name and a look: what "
                "it looks like, for the picture every scene is drawn with")
        found.append({"id": member_id, "kind": kind, "name": name, "look": look})
    return found


def _scene_cast(entry: dict, number: int, known: set) -> List[str]:
    raw = entry.get("cast")
    if raw in (None, []):
        return []
    if isinstance(raw, str):
        raw = [raw]
    if not isinstance(raw, list):
        raise ScenePlanError(
            f'scene {number}: "cast" is a list of the cast ids its picture shows')
    ids: List[str] = []
    for one in raw:
        member_id = _words(one).lower()
        if member_id not in known:
            raise ScenePlanError(
                f"scene {number} shows {one!r}, who is not in the plan's cast"
                + ("" if known else '; name them in "cast" at the top'))
        if member_id not in ids:
            ids.append(member_id)
    if len(ids) > MOST_CAST_PER_SCENE:
        raise ScenePlanError(
            f"scene {number} shows {len(ids)} members of the cast; the most is "
            f"{MOST_CAST_PER_SCENE}, one reference picture for each")
    return ids


#: ``@maria`` in a prompt: a member of the cast, named (``cast.named_in``).
_NAMED = re.compile(r"(?<![\w@])@([a-z0-9][a-z0-9-]{0,39})", re.IGNORECASE)


def _named_in_prompt(prompt: str, number: int, known: set) -> List[str]:
    """The cast ids a prompt names with ``@``, in order. In a plan with a
    cast, an ``@word`` that names nobody is a slip of the pen, and said."""
    ids: List[str] = []
    if not known:
        return ids
    for found in _NAMED.finditer(prompt):
        word = found.group(1).lower()
        member_id = word
        while member_id and member_id not in known:
            cut = member_id.rfind("-")
            member_id = member_id[:cut] if cut > 0 else ""
        if not member_id:
            raise ScenePlanError(
                f"scene {number}'s prompt names @{word}, who is not in the "
                f"plan's cast ({', '.join(sorted(known))})")
        if member_id not in ids:
            ids.append(member_id)
    return ids


def _lines(value: Any, number: int, what: str, first: str, second: str) -> dict:
    """``{"title", "subtitle"}`` 这种两行字：给对象，或者 ``"大字 | 小字"``。"""
    if isinstance(value, str):
        parts = [part.strip() for part in value.split("|")]
        value = {first: parts[0], second: parts[1] if len(parts) > 1 else ""}
    if not isinstance(value, dict):
        raise ScenePlanError(
            f'{what} is an object like {{"{first}": "...", "{second}": "..."}}'
            if not number else
            f'scene {number}: {what} is an object like '
            f'{{"{first}": "...", "{second}": "..."}}'
        )
    return {first: _words(value.get(first)), second: _words(value.get(second))}


_MONTHS = ("jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct",
           "nov", "dec")
#: 没写月份、只写了"初 / 中 / 末"或者季节的日期，落在这一年的哪儿（0 到 1）。
_PARTS_OF_A_YEAR = (
    ("early", 0.15), ("mid", 0.5), ("late", 0.85), ("end of", 0.95),
    ("winter", 0.08), ("spring", 0.3), ("summer", 0.55), ("autumn", 0.8),
    ("fall", 0.8),
)


def timeline_when(date: Any) -> Optional[float]:
    """A date as a number of years, so it can be placed on an axis:
    ``"Nov 12, 1988"`` is about 1988.86, ``"late 1960s"`` about 1968.5.
    ``None`` when it names no year.

    一条日期落在时间轴的哪儿。要有四位数的年份；月份、日子、"late"、季节会
    把它往这一年里面挪。``1970s`` 这样的年代落在它的中间。
    """
    text = _words(date).lower()
    year = re.search(r"(?<!\d)(\d{4})(s)?(?!\d)", text)
    if not year:
        return None
    start, decade = float(year.group(1)), bool(year.group(2))
    rest = text[:year.start()] + " " + text[year.end():]
    share = None
    for position, name in enumerate(_MONTHS):
        if re.search(rf"\b{name}", rest):
            day = re.search(r"(?<!\d)(\d{1,2})(?!\d)", rest)
            share = (position + (min(int(day.group(1)), 31) - 1) / 31.0
                     if day else position + 0.5) / 12.0
            break
    if share is None:
        for word, part in _PARTS_OF_A_YEAR:
            if re.search(rf"\b{word}\b", rest):
                share = part
                break
    if decade:
        return start + 10.0 * (0.5 if share is None else share)
    return start + (0.0 if share is None else share)


def _timeline(value: Any, number: int) -> dict:
    """一段上的时间轴项：一件事（``{"date", "label"}``），或者 ``"end"``。"""
    if isinstance(value, str) and value.strip().lower() in ("end", "off", "stop"):
        return {"end": True}
    ends = isinstance(value, dict) and bool(value.get("end"))
    if ends and not _words(value.get("date")):
        return {"end": True}
    event = _lines(value, number, "timeline", "date", "label")
    if timeline_when(event["date"]) is None:
        raise ScenePlanError(
            f"scene {number}: the timeline date is {event['date']!r}; it needs a "
            'year in figures, like "1978", "Nov 12, 1988" or "late 1960s" '
            '(or write "end" to take the timeline off after this scene)'
        )
    if len(event["date"]) > _TIMELINE_DATE_CHARS:
        raise ScenePlanError(
            f"scene {number}: the timeline date is {len(event['date'])} "
            f"characters; the most is {_TIMELINE_DATE_CHARS} - shorten the month"
        )
    event["label"] = event["label"][:_TIMELINE_LABEL_CHARS]
    if ends:
        event["end"] = True
    return event


def _direction(entry: dict, number: int) -> dict:
    """这一段的"导演"项。没写的不出现在结果里；写错了说是第几段、错在哪。"""
    found: dict = {}

    pause = entry.get("pause_after")
    if pause not in (None, "", 0, False):
        try:
            seconds = float(str(pause).strip().lower().rstrip("s").strip())
        except ValueError:
            raise ScenePlanError(
                f"scene {number}: pause_after is {pause!r}; it is a number of "
                "seconds, like 1 or 0.6"
            ) from None
        if not MIN_PAUSE_SECONDS <= seconds <= MAX_PAUSE_SECONDS:
            raise ScenePlanError(
                f"scene {number}: pause_after is {seconds:g} seconds; it is "
                f"between {MIN_PAUSE_SECONDS:g} and {MAX_PAUSE_SECONDS:g}"
            )
        found["pause_after"] = round(seconds, 2)

    impact = entry.get("impact")
    if impact not in (None, "", False):
        where = "end" if impact is True else _words(impact).lower()
        if where not in ("start", "end"):
            raise ScenePlanError(
                f'scene {number}: impact is {impact!r}; it is "start" or "end" '
                "(of this scene's narration)"
            )
        found["impact"] = where

    music = entry.get("music")
    if music not in (None, "", True):
        word = "off" if music is False else _words(music).lower()
        if word in ("off", "out", "none", "silent"):
            found["music"] = "off"
        elif word != "on":
            raise ScenePlanError(
                f'scene {number}: music is {music!r}; write "off" to drop the '
                "music under this scene, or leave it out"
            )

    ambience = _words(entry.get("ambience")).lower()
    if ambience and ambience != "none":
        if ambience not in AMBIENCES:
            raise ScenePlanError(
                f"scene {number}: ambience is {ambience!r}; it is one of "
                f"{', '.join(AMBIENCES)}"
            )
        found["ambience"] = ambience

    if entry.get("card") not in (None, "", False):
        card = _lines(entry["card"], number, "card", "title", "subtitle")
        if not card["title"]:
            raise ScenePlanError(f"scene {number}: the card has no title")
        if len(card["title"]) > _CARD_TITLE_CHARS:
            raise ScenePlanError(
                f"scene {number}: the card's title is {len(card['title'])} "
                f"characters; the most is {_CARD_TITLE_CHARS}"
            )
        card["subtitle"] = card["subtitle"][:_CARD_SUBTITLE_CHARS]
        found["card"] = card

    # A figure the narration has just said, large in the lower left with a
    # line under it saying what it counts: "7 BODIES / found in her garden".
    if entry.get("stat") not in (None, "", False):
        stat = _lines(entry["stat"], number, "stat", "figure", "caption")
        if not stat["figure"]:
            raise ScenePlanError(
                f'scene {number}: the stat has no figure; write it like '
                '"7 bodies | Found in her garden in three days"'
            )
        for key, most in (("figure", _STAT_FIGURE_CHARS), ("caption", _STAT_CAPTION_CHARS)):
            if len(stat[key]) > most:
                raise ScenePlanError(
                    f"scene {number}: the stat's {key} is {len(stat[key])} "
                    f"characters; the most is {most}"
                )
        found["stat"] = stat

    timeline = entry.get("timeline")
    if timeline not in (None, "", False):
        found["timeline"] = _timeline(timeline, number)

    # 这一段的画面是一张定位地图（``locator_map``），不是画出来的图。
    if entry.get("map") not in (None, "", False):
        try:
            found["map"] = locator_map.checked(entry["map"], number)
        except locator_map.MapError as exc:
            raise ScenePlanError(str(exc)) from None

    sounds = [_sound(value, number) for value in _several(entry, "sound", "sounds")]
    if sounds:
        found["sounds"] = sounds
    effects = [_effect(value, number) for value in _several(entry, "effect", "effects")]
    if effects:
        found["effects"] = effects
    if entry.get("camera") not in (None, "", False):
        found["camera"] = _camera(entry["camera"], number)
    if entry.get("media") not in (None, "", False):
        found["media"] = _media(entry["media"], number)
    return found


def _several(entry: dict, one: str, many: str) -> list:
    """What a scene writes under ``"sound"`` or ``"sounds"``: one, or a list."""
    found = []
    for key in (one, many):
        value = entry.get(key)
        if value in (None, "", False):
            continue
        found.extend(value if isinstance(value, list) else [value])
    return found


def _named_at(value: Any, number: int, what: str) -> Tuple[str, str, dict]:
    """``"boom"``, ``"boom@end"`` or ``{"name": "boom", "at": "end", ...}``."""
    if isinstance(value, dict):
        return _words(value.get("name")), _words(value.get("at")).lower(), value
    if isinstance(value, str):
        name, _, at = value.partition("@")
        return _words(name), _words(at).lower(), {}
    raise ScenePlanError(
        f'scene {number}: a {what} is its name, like "{_EXAMPLES[what]}", or an '
        'object with "name"')


_EXAMPLES = {"sound": "riser_short", "effect": "flash"}


def _sound(value: Any, number: int) -> dict:
    """A sound effect of the catalogue on this scene (``sound_effects``)."""
    from app.services import finishing, sound_effects

    name, at, more = _named_at(value, number, "sound")
    try:
        found = {"name": sound_effects.find(name)}
    except sound_effects.SoundEffectError:
        raise ScenePlanError(
            f"scene {number}: {name!r} is not a sound effect; run "
            "`python -m app.services.scene_plan --catalogue` for the list"
        ) from None
    if at not in ("", "start", "end"):
        raise ScenePlanError(
            f'scene {number}: the sound\'s "at" is {at!r}; it is "start" or "end" '
            "(of this scene's narration)")
    found["at"] = at or "start"
    if more.get("level") not in (None, ""):
        try:
            level = float(more["level"])
        except (TypeError, ValueError):
            raise ScenePlanError(
                f"scene {number}: the sound's level is a number of decibels") from None
        low, high = finishing.LEVEL_RANGE
        if not low <= level <= high:
            raise ScenePlanError(
                f"scene {number}: the sound's level is {level:g} dB; it is "
                f"between {low:g} and {high:+g}")
        if abs(level) >= 0.05:
            found["level"] = round(level, 1)
    return found


def _effect(value: Any, number: int) -> dict:
    """An effect on the picture during this scene (``moment_effects``)."""
    from app.services import moment_effects

    name, at, more = _named_at(value, number, "effect")
    try:
        found = {"name": moment_effects.known(name)}
    except moment_effects.EffectError:
        raise ScenePlanError(
            f"scene {number}: {name!r} is not an effect; it is one of "
            f"{', '.join(moment_effects.EFFECTS)}") from None
    lasting = moment_effects.EFFECTS[found["name"]][1] == "Stretches"
    if at not in ("", "start", "end", "whole"):
        raise ScenePlanError(
            f'scene {number}: the effect\'s "at" is {at!r}; it is "start", "end" '
            'or "whole" (the scene from its first word to its last)')
    # A stretch (black and white) is on for the scene; a moment (a flash)
    # lands where the scene starts.
    found["at"] = at or ("whole" if lasting else "start")
    if more.get("strength") not in (None, ""):
        strength = moment_effects.strength_of(more["strength"])
        if abs(strength - 1.0) >= 0.01:
            found["strength"] = round(strength, 2)
    if more.get("seconds") not in (None, "") and found["at"] != "whole":
        try:
            seconds = float(more["seconds"])
        except (TypeError, ValueError):
            raise ScenePlanError(
                f"scene {number}: the effect's seconds is a number") from None
        if not moment_effects.SHORTEST <= seconds <= moment_effects.LONGEST:
            raise ScenePlanError(
                f"scene {number}: the effect lasts {seconds:g} seconds; it is "
                f"between {moment_effects.SHORTEST:g} and {moment_effects.LONGEST:g}")
        found["seconds"] = round(seconds, 2)
    return found


def _camera(value: Any, number: int) -> dict:
    """A camera move on this scene's picture (``camera_moves``)."""
    from app.services import camera_moves

    if isinstance(value, str):
        value = {"move": value}
    try:
        found = camera_moves.checked(value)
    except camera_moves.CameraError as exc:
        raise ScenePlanError(f"scene {number}: {exc}") from None
    if found is None:
        raise ScenePlanError(
            f'scene {number}: the camera needs a "move"; it is one of '
            f"{', '.join(camera_moves.MOVES)}")
    return found


def _media(value: Any, number: int) -> dict:
    """A video file of the user's own, played before this scene or after it
    with its own sound (``media_clip``)."""
    from app.services import media_clip

    try:
        found = media_clip.checked(value)
    except media_clip.MediaClipError as exc:
        raise ScenePlanError(f"scene {number}: {exc}") from None
    if found is None:
        raise ScenePlanError(
            f'scene {number}: the media clip needs a "file": the full path of a '
            "video file")
    return found


def catalogue() -> str:
    """Everything a plan can name: the sound effects (the ones the app makes
    and the recorded files on this machine), the effects on the picture and
    the camera moves. What ``--catalogue`` prints."""
    from app.services import camera_moves, moment_effects, sound_effects

    lines = ["SOUND EFFECTS  (\"sound\": name, or {\"name\", \"at\": start|end, \"level\": dB})"]
    group = ""
    for sound in sound_effects.catalogue():
        if sound["group"] != group:
            group = sound["group"]
            lines.append(f"  {group}")
        name = sound["name"]
        if name.startswith("file:"):
            name = os.path.splitext(name.split("/")[-1])[0]
        lines.append(
            f"    {name:<22} {sound['label']}, {sound['seconds']:g}s"
            + (", leads up to the moment and ends on it"
               if sound["lands"] >= sound["seconds"] - 0.05
               else ", passes through the moment" if sound["lands"] > 0 else ""))
    lines.append("")
    lines.append("EFFECTS ON THE PICTURE  (\"effect\": name, or {\"name\", \"at\": "
                 "start|end|whole, \"strength\": 0.5 to 1.5, \"seconds\"})")
    group = ""
    for name, (label, heading, seconds, what) in moment_effects.EFFECTS.items():
        if heading != group:
            group = heading
            lines.append(f"  {heading}")
        lines.append(f"    {name:<22} {label}: {what}"
                     + (f" About {seconds:g}s." if heading == "Moments" else ""))
    lines.append("")
    lines.append("CAMERA MOVES  (\"camera\": {\"move\", \"x\", \"y\", \"amount\": 0.08 to 0.8}; "
                 "x and y are 0 to 1 from the top left)")
    for name, (label, what, two) in camera_moves.MOVES.items():
        lines.append(f"    {name:<22} {label}: {what}"
                     + (' Also "x2", "y2".' if two else ""))
    lines.append("")
    lines.append("MEDIA CLIP  (\"media\": the full path of a video file, the same with "
                 "\"@after\", or {\"file\", \"at\": before|after})")
    lines.append("    a video of your own, played before or after that scene with its own sound")
    return "\n".join(lines)


def _title(data: dict, scenes: List[dict]) -> None:
    """片名：打在第几段上。存在那一段的导演项里，跟着那一段的旁白走。"""
    if data.get("title") in (None, "", False):
        return
    raw = data["title"]
    title = _lines(raw, 0, "title", "text", "tagline")
    if not title["text"]:
        raise ScenePlanError('the title has no "text"')
    if len(title["text"]) > _CARD_TITLE_CHARS:
        raise ScenePlanError(
            f"the title is {len(title['text'])} characters; the most is "
            f"{_CARD_TITLE_CHARS}"
        )
    title["tagline"] = title["tagline"][:_CARD_SUBTITLE_CHARS]
    # "on": "black" - the title alone on a black frame, in the silence before
    # its scene, instead of over that scene's darkened picture.
    over = _words(raw.get("on")).lower() if isinstance(raw, dict) else ""
    if over in ("black", "a black frame"):
        title["on"] = "black"
    elif over not in ("", "picture", "the picture"):
        raise ScenePlanError(
            f'the title\'s "on" is {over!r}; it is "black" (alone on a black '
            'frame) or "picture" (over its scene, the usual)'
        )
    # "score": "cold open" - a score made for this video from its first frame
    # up to the title, which it lands on; the video's music comes in after.
    scored = raw.get("score") if isinstance(raw, dict) else None
    if scored is True or _words(scored).lower().replace("-", " ") == "cold open":
        title["score"] = "cold open"
    elif scored not in (None, "", False):
        raise ScenePlanError(
            f'the title\'s "score" is {scored!r}; it is "cold open" (a score '
            "from the first frame up to the title) or left out"
        )
    at = raw.get("scene", 1) if isinstance(raw, dict) else 1
    try:
        at = int(at)
    except (TypeError, ValueError):
        raise ScenePlanError(
            f'the title\'s "scene" is {at!r}; it is the number of the scene '
            "the title appears over, counting from 1"
        ) from None
    if not 1 <= at <= len(scenes):
        raise ScenePlanError(
            f"the title is over scene {at}, and the plan has {len(scenes)} scenes"
        )
    if scenes[at - 1]["direction"].get("card"):
        raise ScenePlanError(
            f"scene {at} has both the title and a card; put the card on "
            "another scene"
        )
    if scenes[at - 1]["direction"].get("stat"):
        raise ScenePlanError(
            f"scene {at} has both the title and a stat; put the stat on "
            "another scene"
        )
    scenes[at - 1]["direction"]["title"] = title


def _strip_fence(text: str) -> str:
    """模型爱把 JSON 包在 ```json 里：剥掉。"""
    match = re.match(r"^\s*```[a-zA-Z]*\s*\n(.*?)\n?\s*```\s*$", text, re.S)
    return match.group(1) if match else text


def _words(value: Any) -> str:
    return " ".join(str(value or "").split())


def look(data: Any) -> str:
    """The finish look a plan or a direction file asks for with a top-level
    ``"look"`` (``"cinematic"``, ``"cold_documentary"``...); ``""`` when it
    does not say, which leaves the choice to the form or the editor."""
    name = _words(data.get("look")) if isinstance(data, dict) else ""
    name = name.strip().lower().replace(" ", "_").replace("-", "_")
    if not name:
        return ""
    from app.services import finishing  # it imports this module

    if name not in finishing.LOOKS:
        raise ScenePlanError(
            f'"look": {name!r} is not a finish look; it is one of '
            f"{', '.join(finishing.LOOKS)}"
        )
    return name


def redirected_look(text: str) -> str:
    """The ``"look"`` of a direction file (see :func:`redirected`)."""
    try:
        data = json.loads(_strip_fence(str(text or "")).strip())
    except ValueError:
        return ""
    return look(data)


def parse(text: str) -> dict:
    """读一份分镜，返回 ``{"subject", "scenes"}``；每一段是
    ``{"narration", "prompt", "photo"}``，``photo`` 是 ``None`` 或
    ``{"kind", "name", "search"}``。读不懂就报 :class:`ScenePlanError`。
    """
    raw = _strip_fence(str(text or "")).strip()
    if not raw:
        raise ScenePlanError("the scene plan is empty")
    try:
        data = json.loads(raw)
    except ValueError as exc:
        raise ScenePlanError(
            f"the scene plan is not valid JSON ({exc}); paste the whole file, "
            "from the first { to the last }"
        ) from exc
    if isinstance(data, list):
        data = {"scenes": data}
    if not isinstance(data, dict) or not isinstance(data.get("scenes"), list):
        raise ScenePlanError(
            'the scene plan needs a "scenes" list; see .claude/skills/scene-plan'
        )
    listed = data["scenes"]
    if not listed:
        raise ScenePlanError("the scene plan has no scenes")
    if len(listed) > MAX_SCENES:
        raise ScenePlanError(
            f"the scene plan has {len(listed)} scenes; the most is {MAX_SCENES}"
        )

    default_url, whole = _top_recording(data)
    plan_cast = _cast_list(data.get("cast"))
    known_cast = {one["id"] for one in plan_cast}
    scenes: List[dict] = []
    for number, entry in enumerate(listed, start=1):
        if not isinstance(entry, dict):
            raise ScenePlanError(f"scene {number} is not an object")
        narration = _words(entry.get("narration"))
        if not narration:
            raise ScenePlanError(f"scene {number} has no narration")
        if not utils.split_string_by_punctuations(narration):
            raise ScenePlanError(
                f"scene {number}: the narration {narration!r} has nothing to say"
            )
        direction = _direction(entry, number)
        prompt = _words(entry.get("prompt"))
        image = _words(entry.get("image")).lower()
        if image == "map":
            # ``"image": "map"`` 只是把话说明白：这一段的画面是地图。
            if "map" not in direction:
                raise ScenePlanError(
                    f'scene {number} says its image is a map but has no "map" '
                    '(lat, lon and label)'
                )
            image = "text"
        if not prompt and "map" in direction:
            # 地图不用提示词。留一句话在那儿：以后想把这一段改回画出来的图，
            # 编辑器里有东西可改。
            prompt = f"A dark documentary locator map showing {direction['map']['label']}"
        if not prompt:
            raise ScenePlanError(f"scene {number} has no prompt for its picture")
        if image in _IMAGE_PHOTO:
            kind = _words(entry.get("photo_kind")).lower() or "thing"
            if kind not in PHOTO_KINDS:
                raise ScenePlanError(
                    f"scene {number}: photo_kind is {kind!r}; it is one of "
                    f"{', '.join(PHOTO_KINDS)}"
                )
            name = _words(entry.get("photo_name"))
            search = _words(entry.get("photo_search")) or name
            if not search:
                raise ScenePlanError(
                    f"scene {number} is drawn from a photo but says neither "
                    "photo_name nor photo_search, so there is nothing to look for"
                )
            photo: Optional[dict] = {"kind": kind, "name": name or search,
                                     "search": search}
        elif image in _IMAGE_TEXT:
            photo = None
        else:
            raise ScenePlanError(
                f'scene {number}: image is {image!r}; it is "text" (drawn from '
                'the prompt) or "photo" (drawn from a real photo)'
            )
        if photo is not None and "map" in direction:
            raise ScenePlanError(
                f"scene {number} is both a map and drawn from a photo; it is one "
                "or the other"
            )
        shows = _scene_cast(entry, number, known_cast)
        # Whoever the prompt names (``@maria``) is in the picture, without
        # being listed again, while there is room for their picture. A photo
        # scene and a map are drawn with nobody's: there a name is written
        # out in the cast's words.
        named = _named_in_prompt(prompt, number, known_cast)
        if photo is None and "map" not in direction:
            for one in named:
                if one not in shows and len(shows) < MOST_CAST_PER_SCENE:
                    shows.append(one)
        if shows and photo is not None:
            raise ScenePlanError(
                f"scene {number} is drawn from a photo and with the cast; it is "
                "one or the other"
            )
        if shows and "map" in direction:
            raise ScenePlanError(
                f"scene {number} is a map, which shows nobody; take its \"cast\" off"
            )
        scenes.append({"narration": narration, "prompt": prompt, "photo": photo,
                       "direction": direction, "cast": shows,
                       "recording": whole or _recording_of(
                           entry.get("recording"), f"scene {number}", default_url)})
    _title(data, scenes)

    # 一句话可以配几张图：前一段不停在标点上，就是这句话还没念完，下一段接着
    # 念。最后一段后面没有东西可接，所以它必须把话说完；停顿是插在两句话
    # 之间的，不能插在一句话中间。
    if not utils.ends_a_sentence(scenes[-1]["narration"]):
        raise ScenePlanError(
            f"scene {len(scenes)} is the last one and its narration stops "
            "mid-sentence; end it with a full stop, question mark or "
            "exclamation mark"
        )
    for number, scene in enumerate(scenes, start=1):
        if scene["direction"].get("pause_after") and not utils.ends_a_spoken_line(
                scene["narration"]):
            raise ScenePlanError(
                f"scene {number} has a pause_after but its sentence goes on in "
                f"scene {number + 1}; put the pause on the scene that ends the "
                "sentence"
            )

    # 配音和字幕是按分句来的，画面按段来：每一句（可能跨几段）占几条字幕，加
    # 起来必须正好是整篇的条数，不然画面对不上声音。
    whole = len(utils.split_string_by_punctuations(
        utils.remove_pause_tags(script_of({"scenes": scenes}))))
    if whole != sum(cue_counts(scenes)):
        raise ScenePlanError(
            "the scenes cannot be lined up with the narration: read as one "
            f"script they make {whole} spoken lines, scene by scene "
            f"{sum(cue_counts(scenes))}. End each sentence with a full stop, "
            "question mark or exclamation mark"
        )
    _check_recordings(scenes)
    return {"subject": _words(data.get("subject")), "scenes": scenes,
            "look": look(data), "cast": plan_cast}


def _recording_of(raw: Any, where: str, default_url: str = "") -> Optional[dict]:
    """``{"url", "parts"}`` out of what a plan wrote: the object, or just the
    parts when the plan gave the address once at the top."""
    if raw in (None, "", False):
        return None
    if isinstance(raw, (str, list)):
        raw = {"parts": raw}
    if not isinstance(raw, dict):
        raise ScenePlanError(
            f'{where}: "recording" is the parts to play ("18:55-19:40"), or '
            '{"url": the YouTube address, "parts": "18:55-19:40"}'
        )
    unknown = sorted(set(raw) - {"url", "parts"})
    if unknown:
        raise ScenePlanError(
            f'{where}: "recording" has "url" and "parts", not {unknown[0]!r}'
        )
    from app.services import footage

    url = _words(raw.get("url")) or default_url
    parts = raw.get("parts")
    if isinstance(parts, list):
        parts = ", ".join(str(part) for part in parts)
    parts = _words(parts)
    if not url:
        raise ScenePlanError(
            f'{where}: "recording" does not say which video; give its "url", '
            'here or once at the top of the plan: "recording": {"url": ...}'
        )
    try:
        footage.video_id(url)
        footage.sound_parts(parts)
    except footage.FootageError as exc:
        raise ScenePlanError(f'{where}: "recording": {exc}') from None
    return {"url": url, "parts": parts}


def _top_recording(data: dict) -> Tuple[str, Optional[dict]]:
    """``(the address scenes may leave out, the recording of every scene)``.

    At the top of a plan ``"recording": {"url"}`` only names the video its
    scenes take their parts from; with ``"parts"`` as well, the whole plan is
    laid over those parts and nothing is narrated.
    """
    raw = data.get("recording")
    if raw in (None, "", False):
        return "", None
    if isinstance(raw, str):
        raw = {"url": raw}
    if isinstance(raw, dict) and set(raw) == {"url"}:
        from app.services import footage

        url = _words(raw.get("url"))
        try:
            footage.video_id(url)
        except footage.FootageError as exc:
            raise ScenePlanError(f'"recording": {exc}') from None
        return url, None
    whole = _recording_of(raw, "the plan")
    return whole["url"], whole


def _check_recordings(scenes: List[dict]) -> None:
    """A stretch of scenes with the same recording is heard as one piece
    between two pieces of narration, so it starts and ends with a sentence."""
    for number, scene in enumerate(scenes, start=1):
        mine = scene.get("recording")
        before = scenes[number - 2] if number > 1 else None
        after = scenes[number] if number < len(scenes) else None
        if mine and scene["direction"].get("pause_after"):
            raise ScenePlanError(
                f"scene {number} plays the recording, which has its own "
                "pauses; remove its pause_after (a pause can go on the "
                "narrated scene before it)"
            )
        if before is not None and before.get("recording") != mine \
                and not utils.ends_a_sentence(before["narration"]):
            raise ScenePlanError(
                f"scene {number - 1} stops mid-sentence where the sound changes "
                "between the narrator and the recording; end it with a full "
                "stop, question mark or exclamation mark"
            )
        if mine and after is not None and after.get("recording") != mine \
                and not utils.ends_a_sentence(scene["narration"]):
            raise ScenePlanError(
                f"scene {number} stops mid-sentence where the recording ends; "
                "end it with a full stop, question mark or exclamation mark"
            )


def recorded(plan_scenes: Any) -> List[int]:
    """The scenes whose words are heard from a recording, not narrated."""
    return [at for at, scene in enumerate(plan_scenes or [], start=1)
            if isinstance(scene, dict) and scene.get("recording")]


def pieces_of(plan_scenes: List[dict]) -> List[Tuple[Optional[dict], List[dict]]]:
    """The plan as the pieces its sound is made of, in order:
    ``[(None, scenes the narrator reads), ({"url", "parts"}, scenes heard
    from that recording), ...]``."""
    pieces: List[Tuple[Optional[dict], List[dict]]] = []
    for scene in plan_scenes:
        mine = scene.get("recording") or None
        if pieces and pieces[-1][0] == mine:
            pieces[-1][1].append(scene)
        else:
            pieces.append((mine, [scene]))
    return pieces


def script_of(plan: dict) -> str:
    """整篇旁白：一句一行。换行是硬的断句点。

    一段停在句号上，后面换行；一段没把话说完（没有标点，或者停在逗号上），
    下一段用空格接上——念出来、字幕上都还是**一句话**，只是画面换了一张。
    把它们也用换行隔开的话，"for them" 和 "to learn what had become of her"
    就成了两句：配音各念各的，字幕也断成两条。

    要停一下的那一段，行尾带一个 ``[pause: 1s]``：配音时照它插一段真的静音
    （``voice.tts``），字幕、关键词那几处本来就会把这种标签去掉。

    One sentence per line. A scene that ends its sentence is followed by a
    line break; a scene that stops before the sentence does is joined to the
    next one with a space, so the sentence is recorded and subtitled whole
    while the picture changes under it.
    """
    parts: List[str] = []
    for scene in plan["scenes"]:
        narration = str(scene.get("narration") or "")
        pause = (scene.get("direction") or {}).get("pause_after")
        parts.append(f"{narration} [pause: {pause:g}s]" if pause else narration)
        parts.append("\n" if pause or utils.ends_a_sentence(narration) else " ")
    return "".join(parts[:-1])


def sentences_of(plan_scenes: List[dict]) -> List[List[int]]:
    """哪几段合起来念的是一条不断开的话：``[[1], [2, 3], [4], ...]``（段号）。

    一段不停在标点上，就和后面那段连着念。逗号是断句点：停在逗号上的那一段
    自己就是一条字幕，不用和后面合。

    The scene numbers that speak one unbroken line together. A scene whose
    narration does not stop at punctuation runs on into the next.
    """
    groups: List[List[int]] = []
    open_group: List[int] = []
    for number, scene in enumerate(plan_scenes, start=1):
        open_group.append(number)
        narration = str(scene.get("narration") or "") if isinstance(scene, dict) else ""
        if utils.ends_a_spoken_line(narration):
            groups.append(open_group)
            open_group = []
    if open_group:
        groups.append(open_group)
    return groups


def cue_counts(plan_scenes: List[dict]) -> List[int]:
    """每一段占几条字幕。几段合念一句时，这一句的条数记在把它念完的那一段上，
    前面几段记 0——所以加起来还是整篇的条数。

    How many subtitle lines each scene accounts for. When several scenes
    share a line, its count goes to the scene that finishes it and the ones
    before it count none, so the total is still the whole script's.
    """
    counts = [0] * len(plan_scenes)
    for group in sentences_of(plan_scenes):
        said = " ".join(
            str(plan_scenes[number - 1].get("narration") or "") for number in group)
        # 停在 `,"` 上的一段：整篇里它后面是空格，那个引号跟着下一条字幕走
        # （`" a pulp history…`），不是单独一条。只有后面换行时它才自成一条。
        #
        # A scene ending `Prairie,"` runs on with a space in the whole script,
        # where the closing quote opens the next line instead of being a line
        # of its own. Only a line break after it (see ``script_of``) leaves it
        # alone on a line.
        last = plan_scenes[group[-1] - 1]
        if not ((last.get("direction") or {}).get("pause_after")
                or utils.ends_a_sentence(last.get("narration"))):
            said = said.rstrip(utils._LINE_CLOSERS)
        counts[group[-1] - 1] = len(utils.split_string_by_punctuations(said))
    return counts


def prompts_of(plan: dict) -> List[str]:
    return [scene["prompt"] for scene in plan["scenes"]]


def stored(plan: dict) -> List[dict]:
    """跟着这条片子走的那一份：每段的旁白、照片和导演项。提示词另存在关键词里。"""
    kept = []
    for scene in plan["scenes"]:
        one = {"narration": scene["narration"], "photo": scene["photo"]}
        if scene.get("direction"):
            one["direction"] = dict(scene["direction"])
        if scene.get("cast"):
            one["cast"] = list(scene["cast"])
        if scene.get("recording"):
            one["recording"] = dict(scene["recording"])
        kept.append(one)
    return kept


def directed(plan_scenes: Any) -> bool:
    """这份分镜自己管不管成片的"导演"：有一段写了就算管。"""
    return any(
        isinstance(scene, dict) and scene.get("direction")
        for scene in plan_scenes or []
    )


#: 给一条已经做出来的片子补导演项时，一段上能写的那几样。
_REDIRECT_FIELDS = ("card", "stat", "impact", "music", "ambience", "pause_after",
                    "map", "timeline", "sound", "sounds", "effect", "effects",
                    "camera", "media")


def _scene_numbers(key: Any, total: int) -> List[int]:
    """``"6"``、``"6-9"``、``"6-9, 12"`` -> 段号。"""
    numbers: List[int] = []
    for part in str(key).replace("–", "-").split(","):
        match = re.fullmatch(r"\s*(\d+)\s*(?:-\s*(\d+))?\s*", part)
        if not match:
            raise ScenePlanError(
                f'"{key}" is not a scene number; write "6", or "6-9" for a run '
                "of scenes"
            )
        first = int(match.group(1))
        last = int(match.group(2) or first)
        if not 1 <= first <= last <= total:
            raise ScenePlanError(
                f'"{key}": the video has scenes 1 to {total}'
            )
        numbers.extend(range(first, last + 1))
    return numbers


def redirected(
    plan_scenes: List[dict], text: str, recorded: Optional[dict] = None,
) -> List[dict]:
    """给一条已经做出来的片子换一份导演项，返回新的那份分镜（原来的不动）。

    旁白已经录好了，所以这里不重写分镜，只写"哪几段上加什么"::

        {
          "look": "cinematic",
          "title": {"text": "The Cadaver Synod", "tagline": "Rome, 897", "scene": 8},
          "scenes": {
            "1": {"card": "January 897 | Rome"},
            "1-7": {"ambience": "room"},
            "6-7": {"music": "off"},
            "48": {"impact": "end"}
          }
        }

    这一份就是全部：没写到的段，原来的导演项去掉。

    停顿（``pause_after``）也可以写：它是往录好的旁白里插一段静音
    （``narration_pauses``），不用重新配音。``recorded`` 是配音时就录进去的那些
    ``{段号: 秒}``——它们在声音里，去不掉也缩不短，所以每一段至少是这么长。
    不给 ``recorded`` 时，分镜里现有的停顿都当成录进去的。

    A direction file for a video that already exists: what to add, keyed by
    scene number or run. It replaces all the direction the plan had. A
    ``pause_after`` is spliced into the recorded narration as silence;
    ``recorded`` names the pauses that were spoken with the voice, which can
    be neither removed nor shortened.
    """
    if not plan_scenes:
        raise ScenePlanError(
            "this video was not made from a scene plan, so there are no "
            "scenes to direct"
        )
    raw = _strip_fence(str(text or "")).strip()
    if not raw:
        raise ScenePlanError("the direction file is empty")
    try:
        data = json.loads(raw)
    except ValueError as exc:
        raise ScenePlanError(f"the direction file is not valid JSON ({exc})") from exc
    if not isinstance(data, dict):
        raise ScenePlanError('the direction file is an object with "title" and "scenes"')
    listed = data.get("scenes") or {}
    if not isinstance(listed, dict):
        raise ScenePlanError(
            'in a direction file "scenes" is an object keyed by scene number, '
            'like {"6-7": {"music": "off"}}'
        )

    total = len(plan_scenes)
    wanted: List[dict] = [{} for _ in range(total)]
    for key, entry in listed.items():
        if not isinstance(entry, dict):
            raise ScenePlanError(f'"{key}" is not an object')
        unknown = sorted(set(entry) - set(_REDIRECT_FIELDS))
        if unknown:
            raise ScenePlanError(
                f'"{key}": {unknown[0]!r} is not something a scene can be given; '
                f"it is one of {', '.join(_REDIRECT_FIELDS)}"
            )
        for number in _scene_numbers(key, total):
            wanted[number - 1].update(entry)

    scenes = []
    for number, (old, entry) in enumerate(zip(plan_scenes, wanted), start=1):
        direction = _direction(entry, number)
        if recorded is None:
            spoken = (old.get("direction") or {}).get("pause_after") or 0.0
        else:
            spoken = recorded.get(number) or 0.0
        if spoken and spoken > direction.get("pause_after", 0.0):
            direction["pause_after"] = spoken
        if direction.get("pause_after") and not utils.ends_a_spoken_line(
                old.get("narration")):
            raise ScenePlanError(
                f"scene {number} has a pause_after but its sentence goes on in "
                f"scene {number + 1}; put the pause on the scene that ends the "
                "sentence"
            )
        scenes.append({**old, "direction": direction})
    _title(data, scenes)
    for scene in scenes:
        if not scene["direction"]:
            del scene["direction"]
    return scenes


def outline(plan_scenes: List[dict]) -> str:
    """一段一行：段号、大约第几秒、已有的导演项、旁白。补导演项之前先看这个。"""
    lines = []
    at = 0.0
    for number, scene in enumerate(plan_scenes, start=1):
        direction = scene.get("direction") or {}
        marks = []
        if direction.get("title"):
            marks.append(f"title: {direction['title'].get('text', '')}")
        if direction.get("card"):
            marks.append(f"card: {direction['card'].get('title', '')}")
        if direction.get("stat"):
            marks.append(f"stat: {direction['stat'].get('figure', '')}")
        if direction.get("map"):
            marks.append(f"map: {direction['map'].get('label', '')}")
        if direction.get("timeline"):
            event = direction["timeline"]
            marks.append("timeline: " + " ".join(
                part for part in (str(event.get("date") or ""),
                                  "end" if event.get("end") else "") if part))
        if direction.get("impact"):
            marks.append(f"impact {direction['impact']}")
        if direction.get("music"):
            marks.append("music off")
        if direction.get("ambience"):
            marks.append(direction["ambience"])
        for sound in direction.get("sounds") or []:
            marks.append(f"sound {sound['name'].split('/')[-1]} at {sound['at']}")
        for effect in direction.get("effects") or []:
            marks.append(f"effect {effect['name']} ({effect['at']})")
        if direction.get("camera"):
            marks.append(f"camera {direction['camera']['move']}")
        if direction.get("media"):
            marks.append(f"media clip {direction['media']['at']}")
        if direction.get("pause_after"):
            marks.append(f"pause {direction['pause_after']:g}s")
        lines.append(
            f"{number:>4}  {int(at // 60)}:{int(at % 60):02d}  "
            + (f"[{'; '.join(marks)}] " if marks else "")
            + str(scene.get("narration") or "")
        )
        at += utils.estimate_spoken_seconds(str(scene.get("narration") or ""))
        at += float(direction.get("pause_after") or 0.0)
    return "\n".join(lines)


#: 一张标题卡在画面上停多久（秒）；两张之间至少隔这么久。
_CARD_GAP_SECONDS = 7.0
#: 配乐让开不到这么久，听不出来：淡出淡入就把它吃掉了。
_MUSIC_OFF_MIN_SECONDS = 6.0
#: 两处让开之间至少隔这么久，配乐才来得及回来。
_MUSIC_OFF_APART_SECONDS = 20.0


def direction_notes(scenes: List[dict]) -> List[str]:
    """导演项用得对不对：太密的卡、听不出来的静音、太多的重音。只是提醒，不拦。

    时间是照字数估的（出片时照录音来），所以这里的秒数只用来比大小。
    """
    lengths = [
        utils.estimate_spoken_seconds(str(scene.get("narration") or ""))
        + float((scene.get("direction") or {}).get("pause_after") or 0.0)
        for scene in scenes
    ]
    starts = [0.0]
    for length in lengths:
        starts.append(starts[-1] + length)
    minutes = starts[-1] / 60.0

    def having(key: str) -> List[int]:
        return [at for at, scene in enumerate(scenes, start=1)
                if (scene.get("direction") or {}).get(key)]

    notes: List[str] = []
    cards = having("card")
    most = max(6, round(minutes / 1.5))
    if len(cards) > most:
        notes.append(
            f"{len(cards)} cards is a lot for {minutes:.0f} minutes - about one "
            f"every 90 seconds ({most} here) is the most that still reads"
        )
    for first, second in zip(cards, cards[1:]):
        apart = starts[second - 1] - starts[first - 1]
        if apart < _CARD_GAP_SECONDS:
            notes.append(
                f"the cards on scenes {first} and {second} are about {apart:.0f}s "
                f"apart - leave {_CARD_GAP_SECONDS:g}s, the first is still on screen"
            )

    stretches: List[List[int]] = []
    for number in having("music"):
        if stretches and number == stretches[-1][1] + 1:
            stretches[-1][1] = number
        else:
            stretches.append([number, number])

    def named(first: int, last: int) -> str:
        return f"scene {first}" if first == last else f"scenes {first}-{last}"

    for first, last in stretches:
        held = starts[last] - starts[first - 1]
        if held < _MUSIC_OFF_MIN_SECONDS:
            notes.append(
                f"the music is off for only about {held:.0f}s in {named(first, last)} "
                f"- under {_MUSIC_OFF_MIN_SECONDS:g}s the fade swallows it; mark "
                "the scenes around it too"
            )
    for (_, last), (first, _end) in zip(stretches, stretches[1:]):
        apart = starts[first - 1] - starts[last]
        if apart < _MUSIC_OFF_APART_SECONDS:
            notes.append(
                f"the music returns for only about {apart:.0f}s between scenes "
                f"{last} and {first} - join the two stretches or drop one"
            )

    # 时间轴：一条轴上只有一件事，标记就没有地方可挪；"end" 前面没有事，
    # 就是什么都没关掉。
    run: List[int] = []
    for number in having("timeline"):
        event = scenes[number - 1]["direction"]["timeline"]
        if event.get("date"):
            run.append(number)
        elif not run:
            notes.append(
                f'scene {number} ends a timeline, and no timeline is showing '
                "there - put the dates on the scenes before it"
            )
        if event.get("end"):
            if len(run) == 1:
                notes.append(
                    f"the timeline on scene {run[0]} has one date - with nothing "
                    "to move to it is a caption; a card says that better"
                )
            run = []
    if len(run) == 1:
        notes.append(
            f"the timeline on scene {run[0]} has one date - with nothing to "
            "move to it is a caption; a card says that better"
        )

    impacts = having("impact")
    most = max(3, math.ceil(minutes / 2.0))
    if len(impacts) > most:
        notes.append(
            f"{len(impacts)} impacts is a lot for {minutes:.0f} minutes - they "
            f"stop landing past one every two minutes ({most} here)"
        )
    return notes


def _runs(numbers: List[int]) -> str:
    """``[3, 4, 5, 9]`` -> ``"3-5, 9"``。"""
    parts: List[List[int]] = []
    for number in numbers:
        if parts and number == parts[-1][1] + 1:
            parts[-1][1] = number
        else:
            parts.append([number, number])
    return ", ".join(str(a) if a == b else f"{a}-{b}" for a, b in parts)


def photo_percent(plan_scenes: List[dict]) -> int:
    """照着照片画的占百分之几：往上取整，份额只多不少（多出来的没有候选）。"""
    total = len(plan_scenes)
    wanted = sum(1 for scene in plan_scenes if scene.get("photo"))
    if not total or not wanted:
        return 0
    return min(100, math.ceil(100.0 * wanted / total))


def report(plan: dict) -> str:
    """写完之后自己看一眼的那几行：几段、多长、几段照着照片画、哪几段太长。"""
    scenes = plan["scenes"]
    seconds = [utils.estimate_spoken_seconds(scene["narration"]) for scene in scenes]
    photos = [at for at, scene in enumerate(scenes, start=1) if scene.get("photo")]

    def having(key: str, value: Any = None) -> List[int]:
        return [
            at for at, scene in enumerate(scenes, start=1)
            if (scene.get("direction") or {}).get(key)
            and (value is None or scene["direction"][key] == value)
        ]

    pauses = sum((scene.get("direction") or {}).get("pause_after", 0.0) for scene in scenes)
    lines = [
        f"{len(scenes)} scenes, about {(sum(seconds) + pauses) / 60.0:.1f} minutes "
        "of narration",
        f"{len(photos)} drawn from a photo ({photo_percent(scenes)}%)"
        + (f": scenes {', '.join(str(at) for at in photos)}" if photos else ""),
    ]
    if plan.get("look"):
        lines.append(f"look: {plan['look']} (the plan chooses the Finish)")
    for member in plan.get("cast") or []:
        shown = [at for at, scene in enumerate(scenes, start=1)
                 if member["id"] in (scene.get("cast") or [])]
        lines.append(
            f"cast: {member['name']} ({member['kind']}) in "
            + (f"scene{'' if len(shown) == 1 else 's'} {_runs(shown)}"
               if shown else "no scene - no picture of it will ever be used")
            + (" - only one scene, nothing has to match it" if len(shown) == 1 else ""))
    heard = recorded(scenes)
    if heard:
        lines.append(
            (f"all {len(scenes)} scenes play" if len(heard) == len(scenes)
             else f"scenes {_runs(heard)} play") + " a recording fetched from "
            "YouTube instead of the narrator; their length above is a guess")
    held = [f"{at} ({length:.0f}s)" for at, length in enumerate(seconds, start=1)
            if length > 9.0]
    if held:
        lines.append(
            "one picture is held for over 9 seconds in scenes " + ", ".join(held)
            + " - consider splitting them"
        )
    shared = [group for group in sentences_of(scenes) if len(group) > 1]
    if shared:
        lines.append(
            f"{len(shared)} sentence{'' if len(shared) == 1 else 's'} spoken "
            "whole across more than one picture: scenes "
            + ", ".join(f"{group[0]}-{group[-1]}" for group in shared)
        )
    # 上一段停在句号上，这一段却以小写字母开头：多半是一句话被拆开、又给前
    # 半句硬加了句号。那样念出来是两句。
    chopped = [
        at for at in range(2, len(scenes) + 1)
        if scenes[at - 1]["narration"][:1].islower()
        and utils.ends_a_sentence(scenes[at - 2]["narration"])
    ]
    if chopped:
        lines.append(
            f"scene{'' if len(chopped) == 1 else 's'} {_runs(chopped)} "
            f"start{'s' if len(chopped) == 1 else ''} in lower case after a "
            "full stop - a sentence divided between two pictures is recorded "
            "as two sentences that way; take the full stop off the first part "
            "so it runs on into the next scene"
        )
    if directed(scenes):
        def counted(key: str, word: str) -> str:
            at = having(key)
            text = f"{len(at)} {word}{'' if len(at) == 1 else 's'}"
            return text + (f" (scene{'' if len(at) == 1 else 's'} {_runs(at)})" if at else "")

        titled = having("title")
        noted = [
            (f"title over scene {titled[0]}"
             + (" (on black)" if scenes[titled[0] - 1]["direction"]["title"].get("on")
                else "")
             + (", a cold-open score before it"
                if scenes[titled[0] - 1]["direction"]["title"].get("score") else "")
             ) if titled else "no title",
            counted("card", "card"),
            *([counted("stat", "stat")] if having("stat") else []),
            f"{len(having('pause_after'))} pause"
            f"{'' if len(having('pause_after')) == 1 else 's'} ({pauses:.1f}s)",
            counted("impact", "impact"),
        ]
        if having("music"):
            noted.append(f"music off in scenes {_runs(having('music'))}")
        for kind in AMBIENCES:
            if having("ambience", kind):
                noted.append(f"{kind} under scenes {_runs(having('ambience', kind))}")
        if having("map"):
            noted.append(f"map on scene{'' if len(having('map')) == 1 else 's'} "
                         f"{_runs(having('map'))}")
        for key, what in (("sounds", "sound effect"), ("effects", "picture effect")):
            count = sum(len(scenes[at - 1]["direction"][key]) for at in having(key))
            if count:
                noted.append(f"{count} {what}{'' if count == 1 else 's'} "
                             f"(scenes {_runs(having(key))})")
        if having("camera"):
            noted.append(f"camera move on scene{'' if len(having('camera')) == 1 else 's'} "
                         f"{_runs(having('camera'))}")
        for at in having("media"):
            one = scenes[at - 1]["direction"]["media"]
            noted.append(f"media clip {os.path.basename(one['file'])} {one['at']} scene {at}")
        dated = [at for at in having("timeline")
                 if scenes[at - 1]["direction"]["timeline"].get("date")]
        if dated:
            noted.append(
                f"{len(dated)} timeline date{'' if len(dated) == 1 else 's'} "
                f"(scenes {dated[0]} to {dated[-1]})")
        lines.append("direction: " + "; ".join(noted))
        # 每张地图标在了哪儿，用数据说一遍：坐标写错了（标到了海里、标到了
        # 另一个国家）这一行一眼就看得出来。
        for at in having("map"):
            place = scenes[at - 1]["direction"]["map"]
            try:
                said = locator_map.where_is(place["lat"], place["lon"])
            except locator_map.MapError as exc:
                said = f"not checked ({exc})"
            lines.append(
                f"map on scene {at}: {place['label']} at {place['lat']:g}, "
                f"{place['lon']:g} is {said}; the view is {place['width_km']:g} km wide"
            )
        lines.extend(direction_notes(scenes))
    else:
        lines.append(
            "no direction (title, cards, timeline, pauses, impacts, music, ambience): the "
            "finishing pass will choose title cards itself and add nothing else"
        )
    return "\n".join(lines)


def photo_candidates(plan_scenes: List[dict], scene_ids: List[str]) -> dict:
    """分镜点了名的段，写成清单里"哪几段值得找照片"的那一项。"""
    found = {}
    for key, scene in zip(scene_ids, plan_scenes):
        photo = scene.get("photo") if isinstance(scene, dict) else None
        if isinstance(photo, dict):
            found[key] = {
                "kind": str(photo.get("kind") or "thing"),
                "score": PHOTO_SCORE,
                "name": str(photo.get("name") or ""),
                "search": str(photo.get("search") or ""),
            }
        else:
            found[key] = {"kind": "none", "score": 0, "name": ""}
    return found


if __name__ == "__main__":  # pragma: no cover - python -m app.services.scene_plan plan.json
    import sys

    if len(sys.argv) != 2:
        sys.exit("usage: python -m app.services.scene_plan <plan.json>\n"
                 "       python -m app.services.scene_plan --catalogue   "
                 "(the sound effects, picture effects and camera moves a plan can name)")
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    if sys.argv[1] == "--catalogue":
        print(catalogue())
        sys.exit(0)
    with open(sys.argv[1], encoding="utf-8") as handle:
        try:
            print(report(parse(handle.read())))
        except ScenePlanError as problem:
            sys.exit(f"not a usable scene plan: {problem}")
