"""The face kit and the poses of a cutout character.

What is held here:

* on a cartoon head (round white eyes with black pupils, a mouth line, two
  brows) the kit finds the eyes, the pupils, the mouth and the brows, takes
  the pupils and the mouth off the head and the brows into their own layers;
* a head without two such eyes keeps its drawn face (an error, nothing changed);
* a plan's mood and faces become the renderer's expressions, on their lines;
  the eyes look towards the other person, mirrored for a flipped puppet;
* a person lying down is one drawing at the standing person's scale, and
  "rises" puts them up, standing, on that line.

Blender and the image server are never reached here.
"""

import json
from unittest.mock import patch

import numpy as np
import pytest
from PIL import Image, ImageDraw

from app.services.cutout import face, poses, scene

from test.services.test_cutout_scenes import LANDSCAPE, good_plan, stage  # noqa: F401

SKIN = (215, 150, 100)


def cartoon_head(eyes=True) -> Image.Image:
    image = Image.new("RGBA", (400, 500), (0, 0, 0, 0))
    draw = ImageDraw.Draw(image)
    draw.ellipse((60, 60, 340, 400), fill=SKIN + (255,), outline=(0, 0, 0, 255), width=6)
    if eyes:
        for cx in (150, 250):
            draw.ellipse((cx - 32, 200 - 32, cx + 32, 200 + 32), fill=(0, 0, 0, 255))
            draw.ellipse((cx - 27, 200 - 27, cx + 27, 200 + 27), fill=(255, 255, 255, 255))
            draw.ellipse((cx - 16, 200 - 16, cx + 16, 200 + 16), fill=(10, 10, 10, 255))
            draw.line((cx - 30, 140, cx + 30, 140), fill=(30, 20, 20, 255), width=9)
    draw.line((170, 300, 230, 300), fill=(20, 20, 20, 255), width=5)
    return image


def test_the_kit_is_found_on_a_cartoon_head():
    kit = face.find(cartoon_head())
    (left, right) = kit["eyes"]
    assert left["c"][0] == pytest.approx(150, abs=2) and right["c"][0] == pytest.approx(250, abs=2)
    assert left["r"] == pytest.approx(27, abs=3) and left["pupil_r"] == pytest.approx(16, abs=3)
    assert left["ring"] == pytest.approx(5, abs=2)
    assert kit["mouth"]["c"] == [pytest.approx(200, abs=3), pytest.approx(300, abs=3)]
    assert kit["mouth"]["w"] == pytest.approx(62, abs=6)
    assert all(brow["c"][1] == pytest.approx(140, abs=3) for brow in kit["brows"])
    assert tuple(kit["skin"]) == SKIN


def test_the_kit_takes_its_features_off_the_head(tmp_path):
    cartoon_head().save(tmp_path / "head.png")
    character = {"parts": [{"id": "body", "image": "body.png", "z": 0},
                           {"id": "head", "image": "head.png", "z": 2, "parent": "body"}]}
    made = face.apply(str(tmp_path), character)
    head = np.asarray(Image.open(tmp_path / "head.png").convert("RGB"))
    assert tuple(head[200, 150]) == (255, 255, 255)          # the pupil is gone
    assert tuple(head[300, 200]) == SKIN                      # so is the mouth line
    assert tuple(head[140, 150]) == SKIN                      # and the brow
    brow = np.asarray(Image.open(tmp_path / "brow_r.png"))
    assert brow[140, 150, 3] > 0 and brow[140, 250, 3] == 0   # the brow is its own layer
    assert [p["id"] for p in made["parts"]][-2:] == ["brow_r", "brow_l"]
    assert made["face"]["kit"]["mouth"]["w"] > 0
    assert (tmp_path / "head_drawn.png").is_file()


def test_a_head_without_two_eyes_keeps_its_face():
    with pytest.raises(face.FaceError, match="eyes"):
        face.find(cartoon_head(eyes=False))


def _compose(stage_dir, plan, **extra):
    with patch.object(scene.places, "layers", return_value=[{"image": "/far.png", "depth": 8}]), \
            patch.object(scene.rig, "character_folder", side_effect=lambda t, who: f"/rigs/{who}"), \
            patch.object(scene.scene_editor, "load_params", return_value=LANDSCAPE), \
            patch.object(scene, "member_name", side_effect=lambda t, who: who.title()), \
            patch.object(poses, "path", side_effect=lambda t, who, pose: f"/rigs/{who}/poses/{pose}"), \
            patch.object(poses, "height_for", return_value=4.2):
        return scene.compose("t", 1, plan, work=str(stage_dir / "work"))[0]


def test_a_mood_and_faces_become_expressions_and_the_eyes_look_at_the_other(stage):  # noqa: F811
    plan = good_plan()
    plan["characters"][0].update(mood="sleepy", faces=[{"line": 2, "face": "surprised"}])
    built = _compose(stage, plan)
    samuel, eli = built["characters"]
    assert samuel["expressions"] == [{"t": 0.0, "face": "sleepy"},
                                     {"t": pytest.approx(2.137), "face": "surprised"}]
    assert samuel["gaze"] == 1.0          # Eli is to his right
    assert eli["gaze"] == 1.0             # Samuel is to Eli's left, and Eli is flipped
    assert built["fps"] == 24


def test_lying_then_rising_is_two_puppets_one_after_the_other(stage):  # noqa: F811
    plan = good_plan()
    plan["characters"][0].update(pose="lying", rises=2, enter=None)
    with patch.object(scene.poses, "path", return_value="/rigs/samuel/poses/lying"):
        assert scene.validate(plan, "t") == []
    built = _compose(stage, plan)
    lying, standing = built["characters"][0], built["characters"][1]
    assert lying["id"] == "samuel_lying" and lying["path"].endswith("poses/lying")
    assert lying["height"] == 4.2 and lying["gestures"] == [] and lying["moves"] == []
    assert lying["show"] == [0.0, pytest.approx(2.137)]
    assert standing["id"] == "samuel" and standing["show"][0] == pytest.approx(2.137)
    assert standing["expressions"][0]["face"] == "sleepy"


def test_a_pose_not_drawn_is_said(stage):  # noqa: F811
    plan = good_plan()
    plan["characters"][1]["pose"] = "kneeling"
    with patch.object(scene.poses, "path", return_value=None), \
            patch.object(scene.poses, "drawn", return_value=["standing"]):
        problems = scene.validate(plan, "t")
    assert any("no 'kneeling' pose" in one for one in problems)


def test_a_pose_is_drawn_at_the_standing_persons_scale(tmp_path):
    """Lying, the figure is as long as the person standing is tall (95%)."""
    rig_dir = tmp_path / "rig"
    (rig_dir / "poses" / "lying").mkdir(parents=True)
    body = Image.new("RGBA", (100, 400), (0, 0, 0, 0))
    ImageDraw.Draw(body).rectangle((30, 100, 70, 399), fill=(1, 1, 1, 255))  # 300 px tall
    body.save(rig_dir / "body.png")
    (rig_dir / "character.json").write_text(json.dumps(
        {"parts": [{"id": "body", "image": "body.png"}]}), encoding="utf-8")
    (rig_dir / "poses" / "lying" / "character.json").write_text(json.dumps(
        {"canvas": [600, 200], "figure": [570, 150]}), encoding="utf-8")
    with patch.object(poses.rig, "folder", return_value=str(rig_dir)):
        height = poses.height_for("t", "samuel", "lying", 8.0)
    person = 8.0 * 300 / 400                     # 6 units tall standing
    assert height == pytest.approx(person * 0.95 / 570 * 200)


def test_a_backdrop_with_people_in_it_is_said(stage):  # noqa: F811
    plan = {**good_plan(), "backdrop": "a group of children playing by the temple wall"}
    problems = scene.validate(plan, "t")
    assert any("nobody in it" in one and "children" in one for one in problems)


def test_getting_up_at_once_waits_for_a_later_line(stage):  # noqa: F811
    """Lying for an instant is not lying: a rise on line 0 moves to the first
    line at least RISE_AFTER into the scene."""
    plan = good_plan()
    plan["characters"][0].update(pose="lying", rises=0, enter=None)
    built = _compose(stage, plan)
    lying = built["characters"][0]
    assert lying["show"][1] >= scene.RISE_AFTER


def test_a_lying_person_lies_on_the_floor_in_the_frame(stage):  # noqa: F811
    plan = good_plan()
    plan["characters"][0].update(pose="lying", enter=None)
    lying = _compose(stage, plan)["characters"][0]
    assert lying["ground"] == pytest.approx(scene.GROUND + scene.POSE_LIFT["lying"])
    assert lying["ground"] > -4.5  # the bottom of the frame


def test_people_walk_in_and_out_by_the_side_nearest_their_place(stage):  # noqa: F811
    """Entering from the far side would walk them through everyone else."""
    plan = good_plan()
    plan["characters"][1].update(enter="left", exit="left")   # Eli stands at x=3
    eli = _compose(stage, plan)["characters"][1]
    assert eli["moves"][0]["x"] == scene.OFF_STAGE and eli["moves"][-1]["x"] == scene.OFF_STAGE


def test_a_book_of_the_bible_is_not_the_person():
    assert scene._names_person("samuel", "o pequeno samuel ouviu")
    assert not scene._names_person("samuel", "leia em primeiro samuel, capitulo tres")
    assert not scene._names_person("samuel", "1 samuel 3")


def test_only_who_the_scene_names_or_shows_is_in_it(stage):  # noqa: F811
    """Scene 1 ("De repente uma voz disse Samuel ... sacerdote Eli") names
    both; a plan for a scene that names nobody may not bring anyone in."""
    people = [{"id": "samuel", "name": "Samuel", "description": "a boy of ten"},
              {"id": "eli", "name": "Eli", "description": "an old priest"}]
    with patch.object(scene.rig, "rigged_members", return_value=people):
        assert scene.present("t", 1) == ["samuel", "eli"]
        assert scene.present("t", 0) == []          # "Um menino ouve seu nome", "a boy"
        problems = scene.validate(good_plan(), "t", 0)
    assert any("not in this scene" in one for one in problems)


def test_light_from_heaven_falls_on_the_person_from_its_line(stage):  # noqa: F811
    plan = {**good_plan(), "light": {"line": 2, "on": "eli", "until": None}}
    built = _compose(stage, plan)
    (light,) = built["effects"]
    assert light["kind"] == "heaven_light" and light["x"] == 3
    assert light["t0"] == pytest.approx(2.137) and light["t1"] == pytest.approx(6.04)


def test_someone_in_the_middle_leaves_away_from_the_others(stage):  # noqa: F811
    plan = good_plan()
    plan["characters"][0].update(x=0, enter=None, exit="right")   # Eli stands at x=3
    samuel = _compose(stage, plan)["characters"][0]
    assert samuel["moves"][-1]["x"] == -scene.OFF_STAGE
