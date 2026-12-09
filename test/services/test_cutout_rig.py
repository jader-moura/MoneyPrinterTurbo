"""Cutting a character into the parts Blender moves.

What is held here, on a drawn figure (outlined head, body, arms apart from the
body, on a plain grey backdrop, like the cast's cutout pictures):

* the backdrop comes off, and a pool of it enclosed by an arm is backdrop too;
* the neck and both shoulders are proposed, and the split gives a head, two
  arms and a body that together are the whole figure, none overlapping;
* a cut may be a polyline; a cut that does not cut its part off says which;
* a loose piece (a curl drawn apart from the head) goes with the nearest part;
* the queue takes cutout work by name and refuses an unknown action.
"""

from unittest.mock import patch

import numpy as np
import pytest
from PIL import Image, ImageDraw

from app.services import scene_editor, scene_regen_queue
from app.services.cutout import parts, rig

INK = (20, 20, 20)
GREY = (214, 214, 214)


def figure_picture(curl: bool = False, hand_on_hip: bool = False) -> Image.Image:
    """A front-view figure, 400 x 800: head, neck, body, arms apart, legs."""
    picture = Image.new("RGB", (400, 800), GREY)
    draw = ImageDraw.Draw(picture)
    draw.rectangle([150, 280, 250, 640], fill=(200, 80, 60), outline=INK, width=4)  # body
    draw.rectangle([185, 240, 215, 290], fill=(220, 160, 120), outline=INK, width=4)  # neck
    draw.ellipse([130, 100, 270, 250], fill=(220, 160, 120), outline=INK, width=4)  # head
    # Arms: from the shoulders, out and down, apart from the body below.
    draw.polygon([(150, 285), (150, 320), (100, 480), (78, 470)], fill=(200, 80, 60), outline=INK)
    draw.polygon([(250, 285), (250, 320), (300, 480), (322, 470)], fill=(200, 80, 60), outline=INK)
    if hand_on_hip:
        draw.rectangle([95, 470, 152, 490], fill=(220, 160, 120), outline=INK, width=3)
    draw.rectangle([160, 640, 190, 760], fill=(80, 60, 40), outline=INK, width=4)  # legs
    draw.rectangle([210, 640, 240, 760], fill=(80, 60, 40), outline=INK, width=4)
    if curl:
        draw.ellipse([276, 110, 288, 122], fill=INK)  # a curl apart from the head
    return picture


def test_the_backdrop_comes_off():
    picture = figure_picture()
    figure = parts.silhouette(picture)
    assert not figure[5, 5] and not figure[790, 395]
    assert figure[400, 200] and figure[170, 200] and figure[400, 110]
    # Between an arm and the body is backdrop.
    assert not figure[460, 140]


def test_a_pool_of_backdrop_enclosed_by_an_arm_is_backdrop():
    figure = parts.silhouette(figure_picture(hand_on_hip=True))
    assert not figure[420, 140]


def test_the_cuts_are_proposed_and_the_parts_are_the_whole_figure():
    picture = figure_picture()
    figure = parts.silhouette(picture)
    proposed = parts.propose_cuts(figure)
    assert set(proposed["cuts"]) == {"head", "arm_l", "arm_r"}, proposed["notes"]
    neck_y = proposed["cuts"]["head"][0][1]
    assert 238 <= neck_y <= 292
    masks = parts.split(picture, figure, proposed["cuts"])
    assert set(masks) == {"body", "head", "arm_l", "arm_r"}
    total = np.zeros_like(figure, dtype=int)
    for mask in masks.values():
        total += mask
    assert (total[figure] == 1).all() and (total[~figure] == 0).all()
    assert masks["head"][170, 200] and masks["arm_r"][460, 95] and masks["arm_l"][460, 305]
    assert masks["body"][500, 200] and masks["body"][750, 175]


def test_a_cut_can_be_a_polyline():
    picture = figure_picture()
    figure = parts.silhouette(picture)
    cuts = parts.propose_cuts(figure)["cuts"]
    y = cuts["head"][0][1]
    cuts["head"] = [[120, y + 10], [180, y + 4], [200, y - 2], [220, y + 4], [280, y + 10]]
    masks = parts.split(picture, figure, cuts)
    assert masks["head"][170, 200]


def test_a_cut_that_does_not_cut_its_part_off_says_which():
    picture = figure_picture()
    figure = parts.silhouette(picture)
    cuts = parts.propose_cuts(figure)["cuts"]
    cuts["arm_l"] = [[260, 300], [262, 305]]  # a dab inside the shoulder
    with pytest.raises(parts.SplitError, match="arm_l"):
        parts.split(picture, figure, cuts)


def test_a_loose_curl_goes_with_the_head():
    picture = figure_picture(curl=True)
    figure = parts.silhouette(picture)
    masks = parts.split(picture, figure, parts.propose_cuts(figure)["cuts"])
    assert masks["head"][116, 282]


def test_a_part_layer_is_the_whole_canvas():
    picture = figure_picture()
    figure = parts.silhouette(picture)
    masks = parts.split(picture, figure, parts.propose_cuts(figure)["cuts"])
    layer = parts.layer(picture, masks["head"])
    assert layer.size == picture.size and layer.mode == "RGBA"
    alpha = np.asarray(layer)[..., 3]
    assert alpha[170, 200] == 255 and alpha[500, 200] == 0


def test_the_body_is_stretched_into_what_a_part_covered():
    rgb = np.zeros((10, 10, 3), np.float32)
    rgb[:, :5] = (200, 100, 50)
    known = np.zeros((10, 10), bool)
    known[:, :5] = True
    wanted = np.zeros((10, 10), bool)
    wanted[:, 5:8] = True
    out = rig._smear(rgb, known, wanted, 5)
    assert np.allclose(out[:, 5:8], (200, 100, 50))
    assert np.allclose(out[:, 8:], 0)


def test_a_hand_left_on_the_body_goes_with_its_arm():
    """Fingers hanging below where the arm's cut ends stay on the body after
    the split: a second hand at the hip once the arm rises. They are told by
    the colour of the arm's own hand, touching the arm, below its shoulder;
    a bit of outline the hand leaves cut off from the body goes with it."""
    width = 600
    rgb = np.zeros((800, width, 3), np.float32)
    rgb[...] = (40, 70, 160)                        # the robe
    skin = (220, 160, 120)
    body = np.zeros((800, width), bool)
    body[200:700, 200:400] = True
    body[500:560, 150:200] = True                   # the fingers, by the hip
    rgb[500:560, 150:200] = skin
    body[300:320, 120:140] = True                   # a speck of outline, off the body
    rgb[300:320, 120:140] = (20, 20, 20)
    arm = np.zeros_like(body)
    arm[250:500, 150:200] = True                    # the arm, cut above the fingers
    rgb[460:500, 150:200] = skin                    # its own hand's top
    masks = {"body": body.copy(), "arm_r": arm.copy()}
    rig._hands_back(masks, rgb, width, {"arm_r": [175, 260]})
    assert masks["arm_r"][530, 175] and not masks["body"][530, 175]
    assert masks["arm_r"][310, 130] and not masks["body"][310, 130]
    assert masks["body"][400, 300] and not masks["arm_r"][400, 300]


def test_the_queue_takes_cutout_work_by_name():
    with patch.object(scene_regen_queue, "_ensure_worker"), \
            patch.object(scene_editor, "_require_idle"):
        scene_regen_queue._reset_for_tests()
        job = scene_regen_queue.enqueue_cutout("t1", "samuel", "fill", "Samuel")
        assert (job["kind"], job["scene_id"], job["direction"]) == ("cutout", "samuel", "fill")
        with pytest.raises(scene_regen_queue.SceneError, match="already queued"):
            scene_regen_queue.enqueue_cutout("t1", "samuel", "fill", "Samuel")
        with pytest.raises(scene_regen_queue.SceneError, match="no cutout action"):
            scene_regen_queue.enqueue_cutout("t1", "samuel", "melt")
        scene_regen_queue._reset_for_tests()


def test_a_finished_cutout_job_keeps_its_note_and_a_failure_its_words():
    from app.services.cutout import jobs

    job = scene_regen_queue._Job(task_id="t1", index=-1, keyword="Samuel", image_style=None,
                                 anchor="samuel", kind=scene_regen_queue.CUTOUT, direction="fill")
    with patch.dict(jobs.ACTIONS, {"fill": ("Filling", lambda t, a: "filled")}):
        scene_regen_queue._run_cutout(job)
    assert (job.state, job.prompt) == ("done", "filled")
    failed = scene_regen_queue._Job(task_id="t1", index=-1, keyword="Samuel", image_style=None,
                                    anchor="samuel", kind=scene_regen_queue.CUTOUT, direction="fill")

    def refuse(_t, _a):
        raise rig.RigError("approve a picture of Samuel first")

    with patch.dict(jobs.ACTIONS, {"fill": ("Filling", refuse)}):
        scene_regen_queue._run_cutout(failed)
    assert (failed.state, failed.error) == ("failed", "approve a picture of Samuel first")
