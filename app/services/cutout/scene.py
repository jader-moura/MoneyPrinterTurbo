"""A scene of a cutout video: its plan, its timing, and its render.

The plan
--------
What happens in the scene, in words a person or a language model can write
(``PLAN_SCHEMA``)::

    {"place": "the-temple-at-shiloh", "near": true,
     "backdrop": "a dark room in the temple at night, a small oil lamp on a stand",
     "characters": [
        {"who": "samuel", "x": -3, "enter": "left", "speaks": [3],
         "gestures": [{"line": 2, "part": "arm_l", "angle": 40, "hold": 1.2}]},
        {"who": "eli", "x": 3, "flip": true}],
     "camera": {"move": "push_in"}}

``backdrop`` is the scene's own background, drawn for it (``backdrops``);
``place`` (optional) is a place of the cast it happens in. ``speaks``: the
lines a person says, when the head moves with the words.

Gestures are tied to a **narration line** of the scene (its number, from 0),
not to a time: the times come from the subtitles (``timing``), so the arm
goes up when the narrator says that line. ``angle`` is how far the part
turns, -60 to 60; for an arm, positive raises it away from the body,
whichever arm and whichever way the character faces.

The timing
----------
Every scene of the video already has its window in the narration
(``scene_editor.planned_windows``) and the subtitles say when each line is
spoken (``subtitle.srt``): a scene's lines are the cues inside its window.

The render
----------
``compose`` turns a plan into the renderer's scene JSON (absolute paths, the
cast's rigs and places). For the video the scene is rendered silent and
exactly as long as its window: the narration is the video's own, laid under
every scene by the existing assembly, so it stays in sync. A preview can
carry its slice of the narration (``with_audio``) to be watched on its own.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
from typing import Any, Optional

from app.services import cast, scene_editor, scene_manifest
from app.services.cutout import blender, face, places, poses, rig
from app.services.scene_manifest import SceneError
from app.utils import utils

FOLDER = os.path.join("cutout", "scenes")
#: The stage at depth 0 is 16 units wide; off stage is past +-8.
OFF_STAGE = 11.5
#: How long an entrance or an exit takes, in seconds.
WALK = 1.3
GROUND = -5.0
#: How much higher than a standing person's feet a pose's lowest point sits.
#: Standing feet are just below the frame; a lying figure's lowest point there
#: would leave most of it out of the picture: it lies on the floor, higher up.
POSE_LIFT = {"lying": 1.5, "sitting": 0.3, "kneeling": 0.3}
HEIGHT = 7.6
CAMERA_MOVES = ("still", "push_in", "pull_out", "pan_left", "pan_right")
#: A person the plan gave no gesture still moves on the line that names them,
#: in a scene at least this long.
AUTO_GESTURE_AFTER = 3.0
PARTS = ("head", "arm_l", "arm_r", "body")
FINISH = {"grain": 0.10, "vignette": 0.45}
#: Frames a second Blender draws: 24, every frame its own, for fluid motion
#: (12 was the "on twos" look of hand-made cutouts, which read as jerky).
FPS = 24

PLAN_SCHEMA: dict = {
    "type": "object",
    "additionalProperties": False,
    "required": ["characters", "camera"],
    "anyOf": [{"required": ["backdrop"]}, {"required": ["place"]}],
    "properties": {
        "place": {"type": ["string", "null"]},
        "backdrop": {"type": "string", "minLength": 8, "maxLength": 400},
        "near": {"type": "boolean"},
        "light": {
            "type": ["object", "null"],
            "additionalProperties": False,
            "required": ["line"],
            "properties": {
                "line": {"type": "integer", "minimum": 0},
                "until": {"type": ["integer", "null"], "minimum": 0},
                "on": {"type": ["string", "null"]},
            },
        },
        "characters": {
            "type": "array", "maxItems": 3,
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": ["who", "x"],
                "properties": {
                    "who": {"type": "string"},
                    "x": {"type": "number", "minimum": -6, "maximum": 6},
                    "flip": {"type": "boolean"},
                    "enter": {"enum": ["left", "right", None]},
                    "exit": {"enum": ["left", "right", None]},
                    "pose": {"enum": ["standing", *poses.POSES]},
                    "rises": {"type": ["integer", "null"], "minimum": 0},
                    "mood": {"enum": list(face.EXPRESSIONS)},
                    "faces": {
                        "type": "array", "maxItems": 6,
                        "items": {
                            "type": "object",
                            "additionalProperties": False,
                            "required": ["line", "face"],
                            "properties": {
                                "line": {"type": "integer", "minimum": 0},
                                "face": {"enum": list(face.EXPRESSIONS)},
                            },
                        },
                    },
                    "speaks": {"type": "array", "maxItems": 12,
                               "items": {"type": "integer", "minimum": 0}},
                    "gestures": {
                        "type": "array", "maxItems": 6,
                        "items": {
                            "type": "object",
                            "additionalProperties": False,
                            "required": ["line", "part", "angle"],
                            "properties": {
                                "line": {"type": "integer", "minimum": 0},
                                "part": {"enum": list(PARTS)},
                                "angle": {"type": "number", "minimum": -60, "maximum": 60},
                                "hold": {"type": "number", "minimum": 0.3, "maximum": 4},
                            },
                        },
                    },
                },
            },
        },
        "camera": {
            "type": "object",
            "additionalProperties": False,
            "required": ["move"],
            "properties": {
                "move": {"enum": list(CAMERA_MOVES)},
                "zoom": {"type": "number", "minimum": 1.0, "maximum": 1.4},
            },
        },
    },
}


class PlanError(SceneError):
    """A plan that cannot be rendered. Says what is wrong with it."""


# ---------------------------------------------------------------------------
# Timing
# ---------------------------------------------------------------------------

_CUE = re.compile(
    r"(\d+):(\d+):(\d+)[,.](\d+)\s*-->\s*(\d+):(\d+):(\d+)[,.](\d+)\s*\n(.*?)(?:\n\s*\n|\Z)",
    re.S)


def _seconds(h, m, s, ms) -> float:
    return int(h) * 3600 + int(m) * 60 + int(s) + int(ms) / 1000.0


def cues(path: str) -> list[dict]:
    """The subtitle cues: [{"start", "end", "text"}], in seconds."""
    try:
        with open(path, encoding="utf-8-sig") as handle:
            text = handle.read().replace("\r\n", "\n")
    except OSError:
        return []
    return [{"start": _seconds(*m.groups()[0:4]), "end": _seconds(*m.groups()[4:8]),
             "text": " ".join(m.group(9).split())} for m in _CUE.finditer(text)]


def _scene(manifest: dict, index: Any) -> tuple[int, dict]:
    scenes = manifest.get("scenes") or []
    try:
        at = int(index)
    except (TypeError, ValueError):
        raise PlanError(f"{index!r} is not a scene number") from None
    if not 0 <= at < len(scenes):
        raise PlanError(f"there is no scene {at + 1}; the video has {len(scenes)}")
    return at, scenes[at]


def timing(task_id: str, index: Any) -> dict:
    """When scene ``index`` is on screen, and the lines spoken in it.

    {"start", "end", "seconds", "lines": [{"text", "start", "end"}]}, the
    lines' times counted from the scene's start."""
    manifest = scene_manifest.load(task_id)
    at, _scene_record = _scene(manifest, index)
    windows = scene_editor.planned_windows(task_id, manifest)
    window = windows[at]
    start, end = float(window["start"]), float(window["end"])
    lines = []
    for cue in cues(str(manifest.get("subtitle_path") or "")):
        middle = (cue["start"] + cue["end"]) / 2
        if start <= middle < end:
            lines.append({"text": cue["text"], "start": round(max(0.0, cue["start"] - start), 3),
                          "end": round(min(end, cue["end"]) - start, 3)})
    return {"index": at, "start": start, "end": end, "seconds": round(end - start, 3),
            "lines": lines}


def narration_slice(task_id: str, index: Any, target: str) -> str:
    """The scene's stretch of the video's narration, as a WAV file."""
    manifest = scene_manifest.load(task_id)
    audio = str(manifest.get("audio_file") or "")
    if not os.path.isfile(audio):
        raise PlanError("this video has no narration recorded yet")
    when = timing(task_id, index)
    os.makedirs(os.path.dirname(target), exist_ok=True)
    subprocess.run([utils.get_ffmpeg_binary(), "-loglevel", "error", "-y", "-ss", f"{when['start']:.3f}",
                    "-t", f"{when['seconds']:.3f}", "-i", audio, "-ac", "1", "-ar", "44100", target],
                   check=True)
    return target


# ---------------------------------------------------------------------------
# From a plan to the renderer's scene
# ---------------------------------------------------------------------------


def _plain(text: str) -> str:
    """Lower case, without accents: "Eli", "ELI" and "Éli" read the same."""
    import unicodedata

    decomposed = unicodedata.normalize("NFKD", str(text or "").lower())
    return "".join(c for c in decomposed if not unicodedata.combining(c))


#: Words before a name that make it a book of the Bible ("1 Samuel",
#: "primeiro Samuel", "the book of Samuel"), not the person.
BOOK_BEFORE = (r"(?:\d|i{1,2}|primeiro|segundo|primeira|segunda|first|second|primer|"
               r"livro de|book of|libro de)\s+$")


def _names_person(name: str, text: str) -> bool:
    for found in re.finditer(rf"\b{re.escape(name)}\b", text):
        if not re.search(r"\b" + BOOK_BEFORE, text[:found.start()]):
            return True
    return False


def present(task_id: str, index: Any) -> list[str]:
    """Who of the rigged cast is in scene ``index``: whoever its narration
    names, or its picture prompt describes (the cast's description is written
    into the prompt of a scene that shows them) or names. A scene of a lamp,
    a scroll or a crowd has nobody."""
    manifest = scene_manifest.load(task_id)
    _at, record = _scene(manifest, index)
    try:
        spoken = " ".join(line["text"] for line in timing(task_id, index)["lines"])
    except (SceneError, KeyError, IndexError):
        spoken = ""
    said = _plain(f"{record.get('narration') or ''} {spoken}")
    shown = _plain(record.get("keyword") or "")
    found = []
    for one in rig.rigged_members(task_id):
        names = [w for w in re.split(r"\W+", _plain(one["name"])) if len(w) > 2]
        named = any(_names_person(n, said) or _names_person(n, shown) for n in names)
        look = _plain(one.get("description") or "")[:40].strip()
        described = bool(look) and look in shown
        if named or described:
            found.append(one["id"])
    return found


def validate(plan: Any, task_id: str, index: Any = None) -> list[str]:
    """What is wrong with ``plan``: against the schema, and against this
    video's cast (only rigged people, only approved places). Empty: none."""
    import jsonschema

    problems = [f"{'/'.join(str(p) for p in error.absolute_path) or 'plan'}: {error.message}"
                for error in jsonschema.Draft202012Validator(PLAN_SCHEMA).iter_errors(plan)]
    if problems:
        return problems
    rigged = {one["id"] for one in rig.rigged_members(task_id)}
    here = set(present(task_id, index)) if index is not None else rigged
    placed = {one["id"] for one in places.approved_places(task_id)}
    crowd = _people_in(str(plan.get("backdrop") or ""), rigged)
    if crowd:
        problems.append(f"backdrop: it must show only the setting, with nobody in it; it names "
                        f"{', '.join(crowd)}")
    if not plan.get("place") and not str(plan.get("backdrop") or "").strip():
        problems.append("plan: give the scene a backdrop (or a place of the cast)")
    if plan.get("place") and plan["place"] not in placed:
        problems.append(f"place: {plan['place']!r} is not an approved place of the cast "
                        f"(the places are: {', '.join(sorted(placed)) or 'none'})")
    seen = set()
    for n, one in enumerate(plan["characters"]):
        if index is not None and one["who"] in rigged and one["who"] not in here:
            problems.append(f"characters/{n}/who: {one['who']!r} is not in this scene: its narration "
                            f"does not name them and its picture does not show them; leave them out")
        if one["who"] not in rigged:
            problems.append(f"characters/{n}/who: {one['who']!r} is not a rigged person of the cast "
                            f"(rigged: {', '.join(sorted(rigged)) or 'nobody'})")
        elif one.get("pose", "standing") != "standing" and                 poses.path(task_id, one["who"], one["pose"]) is None:
            have = ", ".join(poses.drawn(task_id, one["who"])) or "none"
            problems.append(f"characters/{n}/pose: {one['who']!r} has no {one['pose']!r} pose drawn "
                            f"(drawn: {have})")
        if one["who"] in seen:
            problems.append(f"characters/{n}/who: {one['who']!r} is in the scene twice")
        seen.add(one["who"])
    return problems


#: Words that put people in a backdrop (it is drawn behind the puppets, so
#: anyone in it would be a second, still crowd).
PEOPLE_WORDS = ("person", "people", "man", "men", "woman", "women", "boy", "boys", "girl", "girls",
                "child", "children", "kid", "kids", "crowd", "priest", "priests", "family",
                "shepherd", "shepherds", "king", "soldier", "soldiers", "baby", "figure", "figures",
                "hand", "hands", "face", "faces", "arm", "arms", "head", "heads")


def _people_in(backdrop: str, names) -> list[str]:
    words = set(re.findall(r"[a-z]+", backdrop.lower()))
    found = [w for w in PEOPLE_WORDS if w in words]
    found += [n for n in names if n.lower() in words]
    return found


#: A person does not get up sooner than this into a scene: lying for an
#: instant is not lying.
RISE_AFTER = 1.5


def _line_time(lines: list[dict], number: int, seconds: float) -> float:
    if not lines:
        return min(0.5, seconds / 3)
    return lines[min(number, len(lines) - 1)]["start"]


def _camera(camera: dict, seconds: float, focus: float) -> list[dict]:
    move = camera.get("move", "still")
    zoom = float(camera.get("zoom") or 1.25)
    end = max(seconds, 0.5)
    if move == "push_in":
        return [{"t": 0, "x": 0, "y": 0, "zoom": 1.0},
                {"t": end, "x": focus * 0.4, "y": 0.4, "zoom": zoom}]
    if move == "pull_out":
        return [{"t": 0, "x": focus * 0.4, "y": 0.4, "zoom": zoom},
                {"t": end, "x": 0, "y": 0, "zoom": 1.0}]
    if move in ("pan_left", "pan_right"):
        sign = -1 if move == "pan_left" else 1
        return [{"t": 0, "x": -sign * 1.6, "y": 0, "zoom": 1.12},
                {"t": end, "x": sign * 1.6, "y": 0, "zoom": 1.12}]
    # "Still" drifts: a held camera on a paper stage looks like a frozen frame.
    return [{"t": 0, "x": -focus * 0.1, "y": 0, "zoom": 1.02},
            {"t": end, "x": focus * 0.15, "y": 0.15, "zoom": 1.08}]


def _names(task_id: str, who: str) -> list[str]:
    """How the narration may call this person: the cast name and its words."""
    name = member_name(task_id, who)
    words = [w for w in re.split(r"\W+", name.lower()) if len(w) > 2]
    return [name.lower()] + words


def _naming_line(lines: list[dict], names: list[str]) -> Optional[int]:
    for number, line in enumerate(lines):
        text = line["text"].lower()
        if any(re.search(r"\b" + re.escape(n) + r"\b", text) for n in names):
            return number
    return None


def compose(task_id: str, index: Any, plan: dict, *, with_audio: bool = False,
            work: Optional[str] = None) -> tuple[dict, str]:
    """The renderer's scene JSON for scene ``index``, written next to its
    render. Returns (scene, path). Raises PlanError listing what is wrong."""
    problems = validate(plan, task_id)
    if problems:
        raise PlanError("the scene plan cannot be rendered: " + "; ".join(problems))
    manifest = scene_manifest.load(task_id)
    at, record = _scene(manifest, index)
    aspect = str(getattr(getattr(scene_editor.load_params(task_id), "video_aspect", ""), "value",
                         "16:9") or "16:9")
    if aspect != "16:9":
        raise PlanError(f"cutout scenes are staged in 16:9 for now; this video is {aspect}")
    when = timing(task_id, at)
    seconds, lines = when["seconds"], when["lines"]
    work = work or os.path.join(utils.task_dir(task_id), FOLDER, scene_manifest.scene_id(record))
    os.makedirs(work, exist_ok=True)

    from app.services.cutout import backdrops

    backdrop = backdrops.path_for(task_id, plan)
    if backdrop:
        if not os.path.isfile(backdrop):
            raise PlanError("the scene's background is not drawn yet; draw it first")
        background = [{"image": backdrop, **places.FAR}]
        if plan.get("place") and plan.get("near", True):
            background += places.layers(task_id, plan["place"])[1:]
    else:
        background = places.layers(task_id, plan["place"])
        if not plan.get("near", True):
            background = background[:1]
    characters = []
    # Only who is in this scene, whatever an older plan put on the stage.
    here = set(present(task_id, at))
    plan = {**plan, "characters": [one for one in plan["characters"] if one["who"] in here]}
    for one in plan["characters"]:
        x = float(one["x"])
        flip = bool(one.get("flip", False))
        moves = []
        # In and out by the side nearest their place: walking in from the far
        # side crosses everyone else on the way.
        near_side = "left" if x < 0 else "right" if x > 0 else None
        if near_side is None:
            # In the middle: out by the side away from everyone else.
            rest = [float(o["x"]) for o in plan["characters"] if o is not one]
            if rest:
                near_side = "left" if sum(rest) / len(rest) > x else "right"
        if one.get("enter"):
            side = -1 if (near_side or one["enter"]) == "left" else 1
            moves += [{"t": 0, "x": side * OFF_STAGE}, {"t": min(WALK, seconds / 2), "x": x}]
        if one.get("exit"):
            side = -1 if (near_side or one["exit"]) == "left" else 1
            leave = max(seconds - WALK, seconds / 2)
            moves += [{"t": leave, "x": x}, {"t": seconds, "x": side * OFF_STAGE}]
        gestures = []
        wanted = list(one.get("gestures") or [])
        if not wanted and seconds >= AUTO_GESTURE_AFTER and one.get("pose", "standing") == "standing":
            # Nobody stands through a whole scene with their arms down: an
            # arm on the line that names them (or the first line).
            line = _naming_line(lines, _names(task_id, one["who"]))
            wanted = [{"line": line if line is not None else 0,
                       "part": "arm_r" if flip else "arm_l", "angle": 35, "hold": 1.2}]
        for gesture in wanted:
            angle = float(gesture["angle"])
            # Positive raises an arm: the right arm (on the left of the
            # picture) turns the other way to do it.
            if gesture["part"] == "arm_r":
                angle = -angle
            gestures.append({"t": round(_line_time(lines, int(gesture["line"]), seconds), 3),
                             "part": gesture["part"], "rotate": angle, "in": 0.3,
                             "hold": float(gesture.get("hold", 1.2)), "out": 0.35})
        expressions = [{"t": 0.0, "face": one.get("mood") or "neutral"}]
        for change in one.get("faces") or []:
            expressions.append({"t": round(_line_time(lines, int(change["line"]), seconds), 3),
                                "face": change["face"]})
        others = [float(o["x"]) for o in plan["characters"] if o is not one]
        gaze = 0.0
        if others:
            nearest = min(others, key=lambda other: abs(other - x))
            # The pupils move in the puppet's own frame: a flipped one is mirrored.
            gaze = (1.0 if nearest > x else -1.0) * (-1.0 if flip else 1.0)
        talk = []
        for number in one.get("speaks") or []:
            if lines and 0 <= int(number) < len(lines):
                talk.append([lines[int(number)]["start"], lines[int(number)]["end"]])
        standing = {"id": one["who"], "path": rig.character_folder(task_id, one["who"]),
                    "x": x, "ground": GROUND, "height": HEIGHT, "flip": flip,
                    "gestures": gestures, "moves": moves, "talk": talk,
                    "expressions": expressions, "gaze": gaze}
        pose = one.get("pose") or "standing"
        if pose == "standing":
            characters.append(standing)
            continue
        # Lying, sitting, kneeling: one drawing that breathes; it does not
        # walk or gesture. "rises": on that line the person is up, standing.
        posed = {"id": f"{one['who']}_{pose}", "path": poses.path(task_id, one["who"], pose),
                 "x": x, "ground": GROUND + POSE_LIFT.get(pose, 0.0), "flip": flip,
                 "gestures": [], "moves": [],
                 "height": poses.height_for(task_id, one["who"], pose, HEIGHT),
                 "idle": pose != "lying", "blink": False}
        rises = one.get("rises")
        if rises is None or not lines:
            characters.append(posed)
            continue
        up = round(_line_time(lines, int(rises), seconds), 3)
        if up < RISE_AFTER:
            later = [line["start"] for line in lines if line["start"] >= RISE_AFTER]
            up = round(later[0], 3) if later else None
        if up is None or up >= seconds - 0.5:
            characters.append(posed)
            continue
        posed["show"] = [0.0, up]
        standing["show"] = [up, seconds]
        standing["gestures"] = [g for g in gestures if g["t"] >= up]
        standing["moves"] = [m for m in moves if m["t"] >= up] if one.get("exit") else []
        standing["expressions"] = [{"t": 0.0, "face": "sleepy" if pose == "lying" else "neutral"}] + [
            e for e in expressions if e["t"] > up]
        characters += [posed, standing]
    focus = sum(c["x"] for c in characters) / len(characters) if characters else 0.0
    effects = []
    light = plan.get("light")
    if light:
        # Light from heaven: God speaks. On the person named, from the start
        # of its line to the end of its last line (or the scene's end).
        t0 = _line_time(lines, int(light["line"]), seconds)
        last = light.get("until")
        if last is not None and lines:
            t1 = lines[min(int(last), len(lines) - 1)]["end"] + 0.4
        else:
            t1 = seconds
        t1 = min(seconds, max(t1, t0 + 1.5))
        on = next((c["x"] for c in characters if c["id"] == light.get("on")), None)
        if on is None:
            on = next((c["x"] for c in characters if c["id"].split("_")[0] == light.get("on")), 0.0)
        effects.append({"kind": "heaven_light", "x": on, "t0": round(t0, 3), "t1": round(t1, 3)})
    scene: dict = {
        "fps": FPS, "resolution": [1920, 1080], "style": "smooth",
        "seed": int(scene_manifest.scene_id(record), 16) % 10000 if re.fullmatch(
            r"[0-9a-f]+", scene_manifest.scene_id(record) or "") else 7,
        "duration": seconds,
        "background": background,
        "characters": characters,
        "camera": _camera(plan["camera"], seconds, focus),
        "effects": effects,
        # Static paper grain and a slight vignette: the hand-made finish.
        "finish": dict(FINISH),
        "plan": plan,
        "lines": lines,
    }
    if with_audio:
        audio = narration_slice(task_id, at, os.path.join(work, "narration.wav"))
        scene["narration"] = {"audio": audio, "start": 0.0}
    path = os.path.join(work, "preview.json" if with_audio else "scene.json")
    with open(path, "w", encoding="utf-8") as handle:
        json.dump(scene, handle, indent=2, ensure_ascii=False)
    return scene, path


def render(task_id: str, index: Any, plan: dict, *, preview: bool = False) -> str:
    """Renders scene ``index`` from ``plan``. ``preview``: half size, with its
    narration, to watch on its own. Returns the MP4's path."""
    scene, path = compose(task_id, index, plan, with_audio=preview)
    out = os.path.join(os.path.dirname(path), "preview.mp4" if preview else "clip.mp4")
    try:
        blender.render(path, out, scale=0.5 if preview else 1.0, samples=16 if preview else 32)
    except blender.BlenderError as exc:
        raise PlanError(str(exc)) from exc
    return out


# ---------------------------------------------------------------------------
# Plans kept on the scenes
# ---------------------------------------------------------------------------

KEY = "cutout"


def plan_of(task_id: str, index: Any) -> Optional[dict]:
    _at, record = _scene(scene_manifest.load(task_id), index)
    found = record.get(KEY)
    return found.get("plan") if isinstance(found, dict) else None


def keep_plan(task_id: str, index: Any, plan: dict, made: str) -> dict:
    """Saves the plan on the scene (it moves, is copied and is undone with it)."""
    problems = validate(plan, task_id)
    if problems:
        raise PlanError("the scene plan cannot be kept: " + "; ".join(problems))
    with scene_editor._editing(task_id):
        scenes = scene_editor._scenes_or_fail(task_id)
        at, _ = _scene({"scenes": scenes}, index)
        scenes[at][KEY] = {"plan": plan, "made": made}
        scene_manifest.save_scenes(task_id, scenes)
    return plan


def people_and_places(task_id: str) -> dict:
    """What a plan may name: the rigged people and the approved places."""
    return {"people": [{k: one[k] for k in ("id", "name", "description")}
                       for one in rig.rigged_members(task_id)],
            "places": places.approved_places(task_id)}


def member_name(task_id: str, member_id: str) -> str:
    try:
        return cast._find(cast.members(task_id), member_id)["name"]
    except SceneError:
        return member_id
