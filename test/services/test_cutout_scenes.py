"""Cutout scenes: their timing, their plans, and the language model writing them.

What is held here:

* a scene's narration lines are the subtitle cues inside its window, timed
  from the scene's start;
* a plan names only rigged people and approved places, within the stage, and
  what is wrong with it is said;
* a gesture lands on the start of its line; "raise" is positive for either
  arm (the right arm turns the other way);
* the language model's JSON is found in its answer, and what was wrong is
  told back to it until a valid plan comes, or the error says why;
* the scene keeps its plan, and a cutout clip is a clip of the scene.

Blender, Ollama and the image server are never reached here.
"""

from unittest.mock import patch

import pytest

from app.services import scene_manifest
from app.services.cutout import planner, scene

SRT = """1
00:00:00,000 --> 00:00:05,335
Um menino ouve seu nome

2
00:00:13,722 --> 00:00:14,651
De repente

3
00:00:14,651 --> 00:00:15,859
uma voz disse

4
00:00:15,859 --> 00:00:16,417
Samuel

5
00:00:16,417 --> 00:00:19,762
Ele correu até o velho sacerdote Eli
"""

ALLOWED = {"people": [{"id": "samuel", "name": "Samuel", "description": "a boy"},
                      {"id": "eli", "name": "Eli", "description": "an old priest"}],
           "places": [{"id": "temple", "name": "the temple", "description": ""}]}


@pytest.fixture
def stage(tmp_path):
    srt = tmp_path / "subtitle.srt"
    srt.write_text(SRT, encoding="utf-8")
    manifest = {"scenes": [{"id": "a1", "index": 0, "narration": "x", "keyword": "a boy"},
                           {"id": "b2", "index": 1, "narration": "y", "keyword": "a voice"}],
                "subtitle_path": str(srt), "audio_file": "", "audio_duration": 20}
    windows = [{"start": 0.0, "end": 13.722}, {"start": 13.722, "end": 19.762}]
    with patch.object(scene_manifest, "load", return_value=manifest), \
            patch.object(scene.scene_editor, "planned_windows", return_value=windows), \
            patch.object(scene.rig, "rigged_members", return_value=[
                {**one, "folder": f"/rigs/{one['id']}"} for one in ALLOWED["people"]]), \
            patch.object(scene.places, "approved_places", return_value=ALLOWED["places"]):
        yield tmp_path


def good_plan():
    return {"place": "temple", "near": True,
            "characters": [{"who": "samuel", "x": -2.5, "enter": "left",
                            "gestures": [{"line": 2, "part": "arm_l", "angle": 40, "hold": 1.0}]},
                           {"who": "eli", "x": 3, "flip": True,
                            "gestures": [{"line": 1, "part": "arm_r", "angle": 30}]}],
            "camera": {"move": "push_in", "zoom": 1.1}}


def test_a_scenes_lines_are_the_cues_in_its_window(stage):
    when = scene.timing("t", 1)
    assert when["seconds"] == pytest.approx(6.04)
    assert [line["text"] for line in when["lines"]] == [
        "De repente", "uma voz disse", "Samuel", "Ele correu até o velho sacerdote Eli"]
    assert when["lines"][2]["start"] == pytest.approx(2.137)


def test_a_valid_plan_has_nothing_wrong(stage):
    assert scene.validate(good_plan(), "t") == []


@pytest.mark.parametrize("change, said", [
    (lambda p: p.update(place="palace"), "not an approved place"),
    (lambda p: p["characters"][0].update(who="goliath"), "not a rigged person"),
    (lambda p: p["characters"][0].update(x=9), "characters/0/x"),
    (lambda p: p["characters"][0]["gestures"][0].update(angle=90), "angle"),
    (lambda p: p["characters"][0]["gestures"][0].update(part="leg"), "part"),
    (lambda p: p["camera"].update(move="spin"), "move"),
    (lambda p: p["characters"].append(dict(p["characters"][0])), "twice"),
])
def test_what_is_wrong_with_a_plan_is_said(stage, change, said):
    plan = good_plan()
    change(plan)
    problems = scene.validate(plan, "t")
    assert problems and any(said in one for one in problems), problems


def test_a_gesture_lands_on_its_line_and_raising_is_positive_for_either_arm(stage):
    with patch.object(scene.places, "layers", return_value=[{"image": "/far.png", "depth": 8}]), \
            patch.object(scene.rig, "character_folder", side_effect=lambda t, who: f"/rigs/{who}"), \
            patch.object(scene.scene_editor, "load_params",
                         return_value=type("P", (), {"video_aspect": type("A", (), {"value": "16:9"})()})()):
        built, path = scene.compose("t", 1, good_plan(), work=str(stage / "work"))
    samuel, eli = built["characters"]
    assert samuel["gestures"][0]["t"] == pytest.approx(2.137)
    assert samuel["gestures"][0]["rotate"] == 40
    assert eli["gestures"][0]["t"] == pytest.approx(0.929)
    assert eli["gestures"][0]["rotate"] == -30
    assert samuel["moves"][0]["x"] == -scene.OFF_STAGE and samuel["moves"][-1]["x"] == -2.5
    assert built["duration"] == pytest.approx(6.04) and "narration" not in built
    assert built["finish"]["grain"] > 0
    assert built["camera"][-1]["zoom"] == pytest.approx(1.1)


LANDSCAPE = type("P", (), {"video_aspect": type("A", (), {"value": "16:9"})()})()


def test_a_scene_with_a_backdrop_is_drawn_on_its_own_background(stage):
    """Every scene its own picture behind it; the cast's place lends only its
    foreground props. Not drawn yet: said, not rendered on nothing."""
    from app.services.cutout import backdrops

    plan = {**good_plan(), "backdrop": "a dark room at night with an oil lamp"}
    drawn = stage / "backdrop.png"
    layers = [{"image": "/far.png", "depth": 8}, {"image": "/near.png", "depth": -3}]
    with patch.object(scene.places, "layers", return_value=layers), \
            patch.object(scene.rig, "character_folder", side_effect=lambda t, who: f"/rigs/{who}"), \
            patch.object(scene.scene_editor, "load_params", return_value=LANDSCAPE), \
            patch.object(backdrops, "path_for", return_value=str(drawn)):
        with pytest.raises(scene.PlanError, match="not drawn yet"):
            scene.compose("t", 1, plan, work=str(stage / "work"))
        drawn.write_bytes(b"png")
        built, _path = scene.compose("t", 1, plan, work=str(stage / "work"))
    assert [layer["image"] for layer in built["background"]] == [str(drawn), "/near.png"]


def test_a_plan_needs_a_backdrop_or_a_place(stage):
    plan = good_plan()
    plan.update(place=None, backdrop="a hillside at dawn with olive trees")
    assert scene.validate(plan, "t") == []
    plan.pop("backdrop")
    assert any("backdrop" in one for one in scene.validate(plan, "t"))


def test_nobody_stands_still_and_who_speaks_moves_with_the_words(stage):
    """A person the plan gave no gesture raises an arm on the line that names
    them; the lines a person says become their talking spans."""
    plan = good_plan()
    plan["characters"][1]["gestures"] = []
    plan["characters"][0]["speaks"] = [1]
    with patch.object(scene.places, "layers", return_value=[{"image": "/far.png", "depth": 8}]), \
            patch.object(scene.rig, "character_folder", side_effect=lambda t, who: f"/rigs/{who}"), \
            patch.object(scene.scene_editor, "load_params", return_value=LANDSCAPE), \
            patch.object(scene, "member_name", side_effect=lambda t, who: who.title()):
        built, _path = scene.compose("t", 1, plan, work=str(stage / "work"))
    samuel, eli = built["characters"]
    # "Ele correu até o velho sacerdote Eli" is line 3, at 2.695 s; Eli faces left (flip).
    assert eli["gestures"] == [{"t": pytest.approx(2.695), "part": "arm_r", "rotate": -35,
                                "in": 0.3, "hold": 1.2, "out": 0.35}]
    assert samuel["talk"] == [[pytest.approx(0.929), pytest.approx(2.137)]]


def test_a_still_camera_still_drifts():
    keys = scene._camera({"move": "still"}, 6.0, 1.0)
    assert len(keys) == 2 and keys[0]["zoom"] < keys[1]["zoom"]


def test_a_portrait_video_is_refused_for_now(stage):
    portrait = type("P", (), {"video_aspect": type("A", (), {"value": "9:16"})()})()
    with patch.object(scene.scene_editor, "load_params", return_value=portrait), \
            pytest.raises(scene.PlanError, match="16:9"):
        scene.compose("t", 1, good_plan(), work=str(stage / "work"))


def test_the_json_is_found_in_the_models_answer():
    answer = 'Sure!\n```json\n{"place": "temple", "characters": [], "camera": {"move": "still"}}\n```'
    assert planner._json_in(answer)["place"] == "temple"
    assert planner._json_in('<think>{"no": 1}</think> {"a": {"b": 2}}') == {"a": {"b": 2}}
    with pytest.raises(planner.PlannerError):
        planner._json_in("I cannot do that")


def test_what_was_wrong_is_told_back_until_the_plan_holds(stage):
    bad = '{"place": "palace", "characters": [], "camera": {"move": "still"}}'
    good = '{"place": "temple", "characters": [{"who": "eli", "x": 1, "enter": "null"}], "camera": {"move": "still"}}'
    asked = []

    def answer(request, **_kwargs):
        asked.append(request)
        return bad if len(asked) == 1 else good

    with patch.object(planner, "prompt_for", return_value="PROMPT"), \
            patch.object(planner.llm, "_generate_response", side_effect=answer), \
            patch.object(scene, "plan_of", return_value=None):
        plan = planner.write("t", 1)
    assert plan["characters"][0]["enter"] is None
    assert len(asked) == 2 and "not an approved place" in asked[1]


def test_no_valid_plan_in_three_tries_is_an_error(stage):
    with patch.object(planner, "prompt_for", return_value="PROMPT"), \
            patch.object(planner.llm, "_generate_response", return_value="no"), \
            patch.object(scene, "plan_of", return_value=None), \
            pytest.raises(planner.PlannerError, match="3 tries"):
        planner.write("t", 1)


def test_the_prompt_names_the_lines_and_only_what_may_be_used(stage):
    with patch.object(scene, "people_and_places", return_value=ALLOWED):
        prompt = planner.prompt_for("t", 1)
    assert "2: Samuel" in prompt and "samuel (Samuel" in prompt and "temple (the temple)" in prompt


def test_a_scene_keeps_its_plan_and_a_cutout_clip_is_its_clip():
    kept = scene_manifest._normalise_scene(
        {"id": "a1", "material": "C:/t/cutout-a1-0123456789.mp4",
         "cutout": {"plan": good_plan(), "made": "llm"},
         "video": {"mode": "cutout", "file": "cutout-a1-0123456789.mp4"}}, 0)
    assert kept["cutout"]["plan"]["place"] == "temple"
    assert kept["video"]["mode"] == "cutout"
    # Not a mode a scene is marked with for the Wan batch.
    assert "cutout" not in scene_manifest.VIDEO_MODES


def test_a_face_the_kit_does_not_draw_is_neutral():
    plan = planner._tidy({"characters": [{"who": "eli", "mood": "attentive",
                                          "faces": [{"line": 0, "face": "curious"}]}]})
    one = plan["characters"][0]
    assert one["mood"] == "neutral" and one["faces"][0]["face"] == "neutral"
