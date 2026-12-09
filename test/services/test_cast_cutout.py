"""The cast of a cutout video: people drawn to be animated by Blender, chosen
from several.

What is held here:

* a video in a cutout style (``cutout_cartoon``, ``cutout_paper``) draws its
  people whole, from the front, arms away from the body, on a plain
  background, in that style; a place or a thing, and any other style, are
  drawn as they always were;
* "draw N to choose from" draws N pictures, each from its own seed, and leaves
  the picture the member has alone; one that fails does not lose the others;
* choosing a candidate makes it the picture, approved, and clears the rest;
  only a candidate can be chosen;
* the queue carries the count, and a count with a change is refused.

The image server is never reached: every request is answered here.
"""

from unittest.mock import patch

import pytest

from app.models import image_style
from app.services import cast, material, scene_editor, scene_regen_queue
from app.services.cutout import style as cutout_style

from test.services.test_cast import a_video, idle_and_answering, png  # noqa: F401
from test.services.test_new_video import saved  # noqa: F401 - fixture
from test.services.test_prompt_review_before_drawing import (  # noqa: F401
    no_cross_post,
    task_root,
)

CARTOON = image_style.template_for_style("cutout_cartoon")


@pytest.fixture
def drawn(task_root):
    """A video whose pictures are answered here, each one different."""
    task_id = a_video(task_root)
    sent = []

    def request(endpoint, payload):
        sent.append(payload)
        return png(864, 1536, (len(sent) * 40, 10, 10)), ""

    with patch.object(material, "_openai_image_endpoint",
                      return_value=("http://image/v1/images/generations", "zimage-turbo")), \
            patch.object(material, "_request_openai_image", side_effect=request):
        yield task_id, sent


def in_cutout(template=CARTOON):
    return patch.object(scene_editor, "_image_prompt_template", return_value=template)


class TestTheStyles:
    def test_the_two_cutout_looks_are_presets(self):
        for style_id in ("cutout_cartoon", "cutout_paper"):
            style = image_style.get_image_style(style_id)
            assert style is not None and style.cutout
            assert image_style.is_cutout(style.template)
        assert not image_style.is_cutout(image_style.template_for_style("paper_cutout"))
        assert not image_style.is_cutout("")

    def test_the_cartoon_look_is_the_fixed_style_block(self):
        for words in ("thick uniform black outlines", "flat solid colors", "no gradients",
                      "big round white eyes with black pupils", "children's book style"):
            assert words in CARTOON


class TestACutoutPerson:
    def test_is_drawn_in_the_pose_blender_needs_in_the_style(self, drawn):
        task_id, sent = drawn
        with in_cutout():
            cast.draw(task_id, "maria")
        prompt = sent[0]["prompt"]
        assert prompt.startswith("a woman in her thirties, short black bob, green raincoat.")
        assert "the background shows between each arm and the body" in prompt
        assert "no shadow on the ground" in prompt
        assert "plain solid light grey background" in prompt
        assert "thick uniform black outlines" in prompt
        assert "full-length character reference" not in prompt
        assert sent[0]["size"] == "1024x1536"

    def test_a_place_in_a_cutout_video_is_drawn_as_a_place(self, drawn):
        task_id, sent = drawn
        with in_cutout():
            cast.draw(task_id, "the-clock-shop")
        assert "deserted and quiet" in sent[0]["prompt"]
        assert "between each arm" not in sent[0]["prompt"]

    def test_a_person_in_another_style_is_drawn_as_before(self, drawn):
        task_id, sent = drawn
        cast.draw(task_id, "maria")
        assert "full-length character reference" in sent[0]["prompt"]
        assert "between each arm" not in sent[0]["prompt"]


class TestCandidates:
    def test_n_are_drawn_each_from_its_own_seed(self, drawn):
        task_id, sent = drawn
        cast.keep_upload(task_id, "maria", png(), "m.png")
        before = cast.members(task_id)[0]["file"]
        with in_cutout():
            member = cast.draw(task_id, "maria", count=4)
        seeds = [payload["seed"] for payload in sent]
        assert len(seeds) == 4 and len(set(seeds)) == 4
        assert len({payload["prompt"] for payload in sent}) == 1
        assert len(member["candidates"]) == 4
        # The picture it had is untouched until one is chosen.
        assert member["file"] == before

    def test_one_that_fails_does_not_lose_the_others(self, drawn):
        task_id, _sent = drawn
        answers = iter([(png(), ""), (None, "the server said no"), (png(colour=(1, 2, 3)), "")])
        with patch.object(material, "_request_openai_image", side_effect=lambda *_: next(answers)):
            member = cast.draw(task_id, "maria", count=3)
        assert len(member["candidates"]) == 2

    def test_none_drawn_is_an_error_that_says_why(self, drawn):
        task_id, _sent = drawn
        with patch.object(material, "_request_openai_image", return_value=(None, "out of memory")), \
                pytest.raises(cast.CastError, match="out of memory"):
            cast.draw(task_id, "maria", count=2)

    def test_choosing_one_approves_it_and_clears_the_rest(self, drawn):
        task_id, _sent = drawn
        member = cast.draw(task_id, "maria", count=3)
        chosen = member["candidates"][1]
        member = cast.choose(task_id, "maria", chosen)
        assert (member["file"], member["approved"], member["made"]) == (chosen, True, "chosen")
        assert member["candidates"] == []
        assert cast.members(task_id)[0]["approved"]

    def test_only_a_candidate_can_be_chosen(self, drawn):
        task_id, _sent = drawn
        cast.draw(task_id, "maria", count=2)
        with pytest.raises(cast.CastError, match="not one of the candidates"):
            cast.choose(task_id, "maria", "maria-0123456789ab.png")

    def test_the_editor_is_told_of_them_and_of_the_cutout_look(self, drawn):
        task_id, _sent = drawn
        cast.draw(task_id, "maria", count=2)
        described = cast.describe(task_id, check=False)
        maria = next(one for one in described["members"] if one["id"] == "maria")
        assert len(maria["candidates"]) == 2
        assert maria["candidates"][0]["picture"].endswith(maria["candidates"][0]["file"])
        assert described["cutout"] is False
        assert described["candidates"]["default"] == cutout_style.DEFAULT_CANDIDATES

    @pytest.mark.parametrize("count", [0, 7, "many"])
    def test_a_count_out_of_range_is_refused(self, drawn, count):
        task_id, _sent = drawn
        with pytest.raises(cast.CastError):
            cast.check_draw(task_id, "maria", "", count)

    def test_a_change_is_not_drawn_as_candidates(self, drawn):
        task_id, _sent = drawn
        cast.keep_upload(task_id, "maria", png(), "m.png")
        with pytest.raises(cast.CastError, match="not to candidates"):
            cast.check_draw(task_id, "maria", "make her hair grey", 3)


class TestTheQueue:
    @pytest.fixture(autouse=True)
    def no_worker(self):
        with patch.object(scene_regen_queue, "_ensure_worker"):
            yield

    def test_the_count_travels_with_the_job(self, task_root):
        task_id = a_video(task_root)
        job = scene_regen_queue.enqueue_cast(task_id, "maria", "", 4)
        assert job["count"] == 4

    def test_a_job_of_candidates_shows_the_first_one(self, task_root):
        task_id = a_video(task_root)
        job = scene_regen_queue._Job(task_id=task_id, index=-1, keyword="Maria",
                                     image_style=None, anchor="maria",
                                     kind=scene_regen_queue.CAST)
        job.count = 3
        found = {"file": "", "candidates": ["maria-0123456789ab.png", "maria-0123456789ac.png"]}
        with patch.object(cast, "draw", return_value=found) as drew:
            scene_regen_queue._run_cast(job)
        assert drew.call_args.args[3] == 3
        assert (job.state, job.material) == ("done", "maria-0123456789ab.png")
