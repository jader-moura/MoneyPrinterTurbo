"""The language model writes a scene's plan (``scene.PLAN_SCHEMA``).

It is given what it may use and nothing else: the video's rigged people and
approved places by id, the parts that move and how far, the camera moves;
and what the scene is: its narration lines, numbered (a gesture names the
line it lands on), the picture prompt the scene had, and the plan of the
scene before it, so people do not jump about from one scene to the next.

Its answer is JSON, checked against the schema and against the cast
(``scene.validate``). What is wrong is told back to it, and it tries again,
up to ``TRIES`` times. A plan that still does not hold is an error: nothing
half-valid reaches Blender.
"""

from __future__ import annotations

import json
import re
from typing import Any, Optional

from loguru import logger

from app.services import llm, scene_manifest
from app.services.cutout import face, scene
from app.services.scene_manifest import SceneError

TRIES = 3

PROMPT = """You direct one scene of a narrated children's story animated with paper-cutout puppets.
Write the scene's plan as JSON, and nothing else.

THE STAGE: 16 units wide; x goes from -6 (left) to 6 (right); 0 is the middle.
Up to 3 people stand on it, at least 3 units apart. A person faces the viewer;
"flip": true mirrors them (useful for someone on the right facing left).
"enter"/"exit": "left" or "right" to walk in at the start or out at the end, or null.
Walk people in when they first appear in the story or arrive somewhere, and out when they leave.
"pose": "standing" (the default), or another pose the person has (listed with them):
"lying" for someone in bed or asleep, "sitting", "kneeling" (praying). Only standing people
walk and gesture. "rises": the line on which a lying, sitting or kneeling person gets up and
stands (they can then exit), or null.

PEOPLE in this scene (use only these, by id; the narration names them or the picture shows
them; a person not listed here must not appear): {people}
PLACES of the cast (by id): {places}

BACKDROP: every scene has its own background, drawn for it. Write "backdrop": one
sentence describing only the setting this scene happens in, as a picture: where, what
is there, the time of day and the light (for example: "a small bedroom in the temple at
night, a sleeping mat on the floor and an oil lamp glowing on a stand"). NEVER name or
describe a person or an animal in the backdrop. Change it when the story moves to another
spot or another time; keep it the same as the previous scene when nothing moved.
"place": the id of the cast's place the scene happens in, or null if it is somewhere else.

GESTURES: each turns one part of a person, on one narration line, then back.
  "part": "arm_l" or "arm_r" (an arm; positive angle raises it, 20-60),
          "head" (a tilt, -15 to 15), "body" (a lean, -10 to 10).
  "line": the number of the narration line it lands on. "hold": seconds, 0.5-3.
  Give each person 2 to 4 gestures, on the lines that are about them, mixing arms,
  head and body; raise an arm high (45-60) for calling, pointing or surprise.
"speaks": the numbers of the lines this person says or that quote their words.
FACES: "mood" is the person's face at the start of the scene, and "faces" changes it on a
  line: [{{"line": <n>, "face": "<face>"}}]. A face is one of {faces}. Fit them to the story:
  "asleep" for someone sleeping (eyes shut), "sleepy" just woken, "surprised" when they hear
  or see something sudden, "happy", "sad", "scared", "worried", "angry".
LIGHT FROM HEAVEN: only when God's own voice is heard in the narration (a voice calls a name,
God calls, speaks or comes), a soft light shines down from above on the person being called: "light": {{"line": <the line where God speaks>, "until": <its
last line or null>, "on": "<person id>"}}. Never on someone who only talks about God or
understands something about him. Otherwise "light": null.
CAMERA: "move" is one of {moves}; "zoom" 1.0-1.4 (for push_in/pull_out).
"near": true shows foreground props in front of the people.

THE SCENE'S NARRATION (numbered lines):
{lines}

WHAT THE SCENE'S PICTURE WAS TO SHOW: {picture}

THE PREVIOUS SCENE'S PLAN (keep people where they were unless the story moves them): {previous}

VARIETY: scenes follow one another; do not repeat the previous scene's camera move or
gestures unless the story calls for it. Use pans as often as a push.
A gesture belongs to whoever the line is about or who speaks it, on that line.

Answer with one JSON object in this shape (the values here are placeholders):
{{"backdrop": "<the setting, no people>", "light": <null|{{"line": <n>, "until": <n|null>, "on": "<person id>"}}>, "place": <"<place id>"|null>, "near": <true|false>, "characters": [{{"who": "<person id>", "x": <-6..6>, "flip": <true|false>, "pose": "<pose>", "rises": <line number|null>, "enter": <"left"|"right"|null>, "exit": <"left"|"right"|null>, "mood": "<face>", "faces": [{{"line": <line number>, "face": "<face>"}}], "speaks": [<line numbers>], "gestures": [{{"line": <line number>, "part": "<arm_l|arm_r|head|body>", "angle": <number>, "hold": <seconds>}}]}}], "camera": {{"move": "<move>", "zoom": <1.0..1.4>}}}}
"""


class PlannerError(SceneError):
    pass


def _json_in(text: str) -> Any:
    """The first JSON object in the model's answer (it may wrap it in prose or a fence)."""
    text = re.sub(r"<think>.*?</think>", "", str(text or ""), flags=re.S)
    start = text.find("{")
    while start != -1:
        depth = 0
        for at in range(start, len(text)):
            if text[at] == "{":
                depth += 1
            elif text[at] == "}":
                depth -= 1
                if depth == 0:
                    try:
                        return json.loads(text[start:at + 1])
                    except ValueError:
                        break
        start = text.find("{", start + 1)
    raise PlannerError("the language model's answer has no JSON object in it")


def _tidy(plan: Any) -> Any:
    """Small slips a model makes that change nothing: the strings "null",
    angles given as strings."""
    if not isinstance(plan, dict):
        return plan
    if plan.get("place") in ("null", "none", "", "None"):
        plan["place"] = None
    for one in plan.get("characters") or []:
        if not isinstance(one, dict):
            continue
        # A face the kit does not draw ("attentive", "curious") is a slip,
        # not a reason to throw the plan away: it is a neutral face.
        if one.get("mood") is not None and one["mood"] not in face.EXPRESSIONS:
            one["mood"] = "neutral"
        for change in one.get("faces") or []:
            if isinstance(change, dict) and change.get("face") not in face.EXPRESSIONS:
                change["face"] = "neutral"
        if "speaks" in one and not isinstance(one["speaks"], list):
            one["speaks"] = []
        for key in ("enter", "exit", "rises"):
            if one.get(key) in ("null", "none", "", "None"):
                one[key] = None
        for gesture in one.get("gestures") or []:
            if isinstance(gesture, dict):
                for key in ("angle", "hold"):
                    if isinstance(gesture.get(key), str):
                        try:
                            gesture[key] = float(gesture[key])
                        except ValueError:
                            pass
    return plan


def prompt_for(task_id: str, index: int, previous: Optional[dict] = None) -> str:
    allowed = scene.people_and_places(task_id)
    if not allowed["people"]:
        raise PlannerError("rig at least one person of the cast first: a plan can only use those")
    manifest = scene_manifest.load(task_id)
    record = manifest["scenes"][index]
    when = scene.timing(task_id, index)
    lines = "\n".join(f"{n}: {line['text']}" for n, line in enumerate(when["lines"])) \
        or f"0: {record.get('narration') or ''}"
    from app.services.cutout import poses

    here = set(scene.present(task_id, index))
    people = "; ".join(f"{p['id']} ({p['name']}: {p['description'][:160]}; poses: "
                       f"{', '.join(poses.drawn(task_id, p['id'])) or 'standing'})"
                       for p in allowed["people"] if p["id"] in here) or (
        'NOBODY: no one of the cast is in this scene, "characters" must be [] and the '
        "backdrop shows what the scene's picture was to show")
    places_ = "; ".join(f"{p['id']} ({p['name']})" for p in allowed["places"]) or "none"
    return PROMPT.format(
        people=people, places=places_, moves=", ".join(scene.CAMERA_MOVES), lines=lines,
        faces=", ".join(face.EXPRESSIONS),
        picture=str(record.get("keyword") or "")[:600],
        previous=json.dumps(previous, ensure_ascii=False) if previous else "none (this is the first)")


def write(task_id: str, index: Any) -> dict:
    """The plan for scene ``index``, written by the language model and checked.
    Raises PlannerError when no valid plan came back in ``TRIES`` tries."""
    manifest = scene_manifest.load(task_id)
    at = int(index)
    if not 0 <= at < len(manifest["scenes"]):
        raise PlannerError(f"there is no scene {at + 1}")
    previous = scene.plan_of(task_id, at - 1) if at > 0 else None
    asked = prompt_for(task_id, at, previous)
    problems: list[str] = []
    answer = ""
    for attempt in range(1, TRIES + 1):
        request = asked if not problems else (
            asked + "\nYOUR LAST ANSWER WAS:\n" + answer[:2000]
            + "\nIT HAS THESE PROBLEMS, FIX THEM:\n- " + "\n- ".join(problems[:12]))
        answer = llm._generate_response(request, without_thinking=True)
        try:
            plan = _tidy(_json_in(answer))
        except PlannerError as exc:
            problems = [str(exc)]
            continue
        problems = scene.validate(plan, task_id, at)
        if not problems:
            logger.info(f"scene {at + 1} of {task_id} planned in {attempt} tries")
            return plan
        logger.info(f"scene {at + 1} plan, try {attempt}: {problems}")
    raise PlannerError(f"the language model did not write a valid plan for scene {at + 1} in "
                       f"{TRIES} tries: " + "; ".join(problems[:5]))


def write_and_keep(task_id: str, index: Any) -> dict:
    plan = write(task_id, index)
    scene.keep_plan(task_id, index, plan, made="llm")
    return plan
