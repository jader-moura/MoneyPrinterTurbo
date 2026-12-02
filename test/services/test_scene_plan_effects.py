"""A scene plan can direct the sound effects, the effects on the picture and
the camera moves, by name.

Pinned here:

* each is written on a scene, by its name, in a short form or in full, and
  one that is not in the catalogue is refused by scene number;
* a sound is found by the name a person would write (the file's name, its
  label), not only by the catalogue's own key;
* the render places them on the words of the scene: a sound's point at the
  scene's start or end, a moment at its start, a stretch over the whole scene;
* the editor is given them as pieces, so the first change by hand keeps them;
* a camera move is put on its scene when the video is made, and a still with
  one is made still before it is rendered;
* the checker lists what a plan can name, and the skill has the same lists.
"""

import json
from pathlib import Path
from unittest.mock import patch

import pytest

from app.services import camera_moves, direction_items, direction_preview, finishing
from app.services import moment_effects, scene_editor, scene_manifest, scene_plan
from app.services import sound_effects, timeline

from test.services.test_direction_items import _items, _words  # noqa: F401
from test.services.test_direction_preview import (  # noqa: F401 - fixtures
    LINES,
    _from_the_subtitles,
    _task,
    forgotten,
    task_root,
)

SKILL = (Path(__file__).resolve().parents[2]
         / ".claude/skills/scene-plan/SKILL.md").read_text(encoding="utf-8")


@pytest.fixture(autouse=True)
def timed_from_the_subtitles():
    with _from_the_subtitles():
        yield


def _plan(*directions):
    scenes = [{"narration": line, "prompt": "a picture", **(extra or {})}
              for line, extra in zip(LINES, list(directions) + [None] * len(LINES))]
    return scene_plan.parse(json.dumps({"subject": "x", "scenes": scenes}))


def _direction(extra):
    return _plan(extra)["scenes"][0].get("direction") or {}


class TestWritingThem:
    def test_a_sound_by_its_name(self):
        assert _direction({"sound": "boom"})["sounds"] == [{"name": "boom", "at": "start"}]

    def test_where_it_lands_and_how_loud(self):
        found = _direction({"sounds": ["riser_short@start",
                                       {"name": "boom", "at": "end", "level": -4}]})
        assert found["sounds"] == [{"name": "riser_short", "at": "start"},
                                   {"name": "boom", "at": "end", "level": -4.0}]

    def test_a_sound_is_found_the_way_a_person_writes_it(self):
        assert _direction({"sound": "Riser, 2 seconds"})["sounds"][0]["name"] == "riser_short"
        assert _direction({"sound": "Sub Drop"})["sounds"][0]["name"] == "sub_drop"

    def test_a_moment_lands_at_the_start_and_a_stretch_covers_the_scene(self):
        found = _direction({"effects": ["flash", "bw"]})["effects"]
        assert found == [{"name": "flash", "at": "start"}, {"name": "bw", "at": "whole"}]

    def test_an_effect_in_full(self):
        (found,) = _direction(
            {"effect": {"name": "shake", "at": "end", "strength": 1.5, "seconds": 0.8}}
        )["effects"]
        assert found == {"name": "shake", "at": "end", "strength": 1.5, "seconds": 0.8}

    def test_a_camera_move_by_its_name_or_in_full(self):
        assert _direction({"camera": "push_in"})["camera"] == {
            "move": "push_in", "x": 0.5, "y": 0.5, "amount": 0.3}
        found = _direction({"camera": {"move": "pan", "x": 0.2, "y": 0.4, "x2": 0.8}})
        assert (found["camera"]["move"], found["camera"]["x2"]) == ("pan", 0.8)

    def test_what_is_not_in_the_catalogue_is_refused_by_scene_number(self):
        with pytest.raises(scene_plan.ScenePlanError, match="scene 1: 'kazoo' is not a sound"):
            _plan({"sound": "kazoo"})
        with pytest.raises(scene_plan.ScenePlanError, match="scene 1: 'sparkle' is not an effect"):
            _plan({"effect": "sparkle"})
        with pytest.raises(scene_plan.ScenePlanError, match="scene 1: 'spin' is not a camera"):
            _plan({"camera": "spin"})
        with pytest.raises(scene_plan.ScenePlanError, match='"at" is \'middle\''):
            _plan({"sound": "boom@middle"})

    def test_a_scene_without_them_has_the_direction_it_had(self):
        assert _direction({"impact": "end"}) == {"impact": "end"}

    def test_they_are_counted_in_the_report_and_shown_in_the_outline(self):
        plan = _plan({"sound": "boom", "effect": "flash"}, {"camera": "push_in"})
        said = scene_plan.report(plan)
        assert "1 sound effect (scenes 1)" in said and "1 picture effect (scenes 1)" in said
        assert "camera move on scene 2" in said
        stored = scene_plan.stored(plan)
        listed = scene_plan.outline(stored)
        assert "sound boom at start" in listed and "effect flash (start)" in listed
        assert "camera push_in" in listed


class TestCarryingThemOut:
    def _directed(self, task_root, *directions):
        plan = _plan(*directions)
        return _task(task_root, directions=[
            scene.get("direction") for scene in scene_plan.stored(plan)])

    def test_the_render_places_them_on_the_scenes_words(self, task_root):
        task_id = self._directed(
            task_root, None, None,
            {"sounds": ["riser_short", "boom@end"], "effects": ["flash", "bw"]})
        rendered = finishing.directed_as_made(
            str(task_root / task_id), None, _words(task_root, task_id), 30.3)

        # The third line is spoken from 6.0 to 7.0.
        assert [(round(at, 2), name) for at, name, _ in rendered.effects] == [
            (5.95, "riser_short"), (7.05, "boom")]
        assert [(round(a, 2), round(b, 2), name) for a, b, name, _ in rendered.fx] == [
            (5.95, 6.4, "flash"), (6.0, 7.0, "bw")]

    def test_the_editor_is_given_them_as_pieces(self, task_root):
        task_id = self._directed(
            task_root, None, None, {"sound": "boom", "effect": "shake"})
        found = direction_preview.describe(task_id)

        assert found["state"] == "ready" and not found["by_hand"]
        assert sorted(item["kind"] for item in found["items"]) == ["effect", "fx"]
        assert found["effects"][0]["label"] == "Boom" and found["fx"][0]["name"] == "shake"

    def test_the_first_change_by_hand_keeps_them(self, task_root):
        task_id = self._directed(
            task_root, None, None, {"sounds": [{"name": "boom", "level": -4}], "effect": "bw"})
        before = direction_preview.describe(task_id)

        after = direction_items.add(task_id, "impact", 10.0)
        assert after["by_hand"]
        assert after["effects"] == before["effects"] and after["fx"] == before["fx"]
        assert after["effects"][0]["level"] == -4.0

    def test_effects_do_not_wait_on_sound_design_but_sounds_do(self, task_root):
        task_id = self._directed(task_root, {"sound": "boom", "effect": "flash"})
        with patch.object(finishing.config, "finish",
                          {"word_timing": "cues", "sound_design": False}, create=True):
            rendered = finishing.directed_as_made(
                str(task_root / task_id), None, _words(task_root, task_id), 30.3)
        assert rendered.effects == [] and len(rendered.fx) == 1


class TestTheCamera:
    def test_it_is_put_on_its_scene_when_the_video_is_made(self, task_root):
        from test.services.test_scene_editor import _reviewed_task
        task_id, _ = _reviewed_task(task_root, scenes=3)
        planned = [{"narration": "a"},
                   {"narration": "b", "direction": {"camera": camera_moves.checked(
                       {"move": "punch_in", "x": 0.3, "y": 0.4})}},
                   {"narration": "c"}]
        with patch("app.services.scene_editor._require_idle"):
            assert scene_editor.place_planned_cameras(task_id, planned) == 1

        scenes = scene_manifest.load(task_id)["scenes"]
        assert scenes[1]["camera"]["move"] == "punch_in" and "camera" not in scenes[0]
        # The program's doing: nothing for the user to undo.
        assert scene_editor.history_state(task_id)["undo"] == 0

    def test_a_still_with_one_is_made_still_before_it_is_rendered(self, task_root):
        from test.services.test_scene_editor import _reviewed_task
        task_id, materials = _reviewed_task(task_root, scenes=2)
        scenes = scene_manifest.load(task_id)["scenes"]
        scenes[0]["camera"] = camera_moves.checked({"move": "push_in"})
        made = []

        def still(task, material, motion):
            made.append(motion)
            return material

        timed = {"trim_start": 0.0, "trim_end": 3.0, "duration": 3.0,
                 "source_duration": 3.0, "clamped": False}
        with patch.object(timeline, "motion_of", return_value="varied"), \
                patch.object(timeline, "ensure_image_motion", side_effect=still), \
                patch.object(timeline, "probe_duration", return_value=3.0), \
                patch.object(timeline, "normalise_timing", return_value=timed, create=True):
            entries = timeline.build_edit_list(task_id, scenes, clip_speed=1.0)

        # Only the scene with the move, and only once.
        assert made == ["static"]
        assert entries[0]["camera"]["move"] == "push_in" and "camera" not in entries[1]


class TestTheLists:
    def test_the_checker_prints_everything_a_plan_can_name(self):
        printed = scene_plan.catalogue()
        for name in sound_effects.MADE:
            assert f"    {name} " in printed or f"    {name:<22}" in printed, name
        for name in moment_effects.EFFECTS:
            assert f"    {name:<22}" in printed, name
        for name in camera_moves.MOVES:
            assert f"    {name:<22}" in printed, name

    def test_a_riser_is_said_to_end_on_the_moment_and_a_whoosh_to_pass_through(self):
        printed = scene_plan.catalogue()
        riser = next(line for line in printed.splitlines() if "riser_short" in line)
        whoosh = next(line for line in printed.splitlines() if " whoosh " in line)
        boom = next(line for line in printed.splitlines() if " boom " in line)
        assert "ends on it" in riser and "passes through" in whoosh
        assert "moment" not in boom

    def test_the_skill_names_every_effect_move_and_made_sound(self):
        for name in list(sound_effects.MADE) + list(moment_effects.EFFECTS) \
                + list(camera_moves.MOVES):
            assert f"`{name}`" in SKILL, f"{name} is missing from the scene-plan skill"
        assert "--catalogue" in SKILL
