"""The cast: the people, places and things that come back in several scenes.

Each one gets a picture of its own, the user approves it, and only then are the
scenes drawn: the ones that show members with their pictures, by the model that
keeps what reference pictures show, so Maria has the same face in every scene.

What is held here:

* the language model's answer is read the way it is meant to be: ids carried
  from one chunk of scenes to the next, nobody kept who is in one scene only,
  people first;
* the cast is on the scenes and moves with them, and a scene plan can name it;
* nothing is drawn before the cast is approved, and a scene with members is
  drawn with their pictures while a scene without is drawn as it always was;
* the image request carries the pictures and an instruction that names them,
  and an image server that ignores them is caught rather than believed.
"""

import base64
import io
import json
from unittest.mock import patch

import pytest
from PIL import Image

from app.config import config
from app.models import image_style
from app.models.schema import NewVideoRequest, VideoParams
from app.services import (
    cast,
    llm,
    material,
    new_video,
    scene_editor,
    scene_manifest,
    scene_plan,
    scene_regen_queue,
)

from test.services.test_new_video import _fields, saved  # noqa: F401 - fixture
from test.services.test_prompt_review_before_drawing import (  # noqa: F401
    _params,
    _run_to_the_checkpoint,
    no_cross_post,
    task_root,
)


# The real question, before the fixture below stands in for the answer.
ASK_THE_IMAGE_SERVER = cast._ask_the_image_server


def png(width=600, height=900, colour=(200, 60, 40)) -> bytes:
    buffer = io.BytesIO()
    Image.new("RGB", (width, height), colour).save(buffer, format="PNG")
    return buffer.getvalue()


# What the language model "finds" in the ten scenes of the checkpoint video.
# The brass clock is in one scene only, so it is not worth a picture.
FOUND = {
    "members": {
        "P1": {"kind": "place", "name": "the clock shop",
               "look": "a narrow shop full of clocks, dark wood panelling"},
        "C1": {"kind": "character", "name": "Maria",
               "look": "a woman in her thirties, short black bob, green raincoat"},
        "T1": {"kind": "thing", "name": "the brass clock",
               "look": "a round brass wall clock"},
    },
    "scenes": [["P1"], ["C1", "P1"], [], ["C1"], ["T1"], [], ["C1"], [], ["P1"], []],
}


@pytest.fixture(autouse=True)
def idle_and_answering():
    """No task is running, the queue is empty, and the image server says it
    can draw with references, unless a test says otherwise.

    The image server's address is a port nothing listens on: the queue's
    worker thread outlives the test that started it, and one left over from
    another file would otherwise draw the jobs queued here on the real local
    image server (which once took it down in the middle of a video batch)."""
    scene_regen_queue._reset_for_tests()
    cast._AVAILABLE.update(at=0.0, answer=None)
    with patch.object(scene_editor.sm.state, "get_task", return_value=None), \
            patch.dict(config.app, {"openai_image_base_url": "http://127.0.0.1:9/v1",
                                    "openai_image_model": "zimage-turbo"}), \
            patch.object(cast, "_ask_the_image_server",
                         return_value={"ok": True, "reason": "", "model": "qwen"}):
        yield
    scene_regen_queue._reset_for_tests()


def a_video(task_root, task_id="cast", found=FOUND):
    """The checkpoint video, with a cast found when its scenes were cut."""
    with patch.object(llm, "find_cast", return_value=found) as asked:
        _run_to_the_checkpoint(task_root, task_id, params=_params(consistent_cast=True))
    assert asked.called
    return task_id


def scene_casts(task_id):
    return [scene.get("cast", []) for scene in scene_manifest.load(task_id)["scenes"]]


def approve_everyone(task_id):
    for member in cast.members(task_id):
        cast.keep_upload(task_id, member["id"], png(), "mine.png")
        cast.approve(task_id, member["id"])


# ---------------------------------------------------------------------------


class TestReadingTheModel:
    """``llm.find_cast``: lines, not JSON, and the list carried along."""

    def test_ids_are_carried_from_one_chunk_to_the_next(self):
        answers = iter([
            "NEW|C1|character|Maria|a woman in her thirties, green raincoat\n"
            "1|C1\n2|-",
            "3|C1",
        ])
        asked = []

        def reply(request, **_kwargs):
            asked.append(request)
            return next(answers)

        with patch.object(llm, "CAST_CHUNK", 2), \
                patch.object(llm, "_generate_response", side_effect=reply):
            found = llm.find_cast("clocks", [("one", "a"), ("two", "b"), ("three", "c")])
        assert found["scenes"] == [["C1"], [], ["C1"]]
        assert found["members"]["C1"]["name"] == "Maria"
        assert "C1|character|Maria|a woman in her thirties" in asked[1]
        assert "(nothing yet)" in asked[0]

    def test_an_id_nobody_declared_is_dropped_and_three_is_the_most(self):
        reply = ("NEW|C1|character|Ana|a girl\nNEW|C2|character|Bo|a boy\n"
                 "NEW|P1|place|the yard|a yard\nNEW|T1|thing|a kite|a red kite\n"
                 "1|C1, C2, P1, T1\n2|C9")
        with patch.object(llm, "_generate_response", return_value=reply):
            found = llm.find_cast("", [("a", "a"), ("b", "b")])
        assert found["scenes"] == [["C1", "C2", "P1"], []]

    def test_a_kind_it_got_wrong_comes_from_the_id(self):
        reply = "NEW|P1|building|the mill|an old stone mill\n1|P1"
        with patch.object(llm, "_generate_response", return_value=reply):
            found = llm.find_cast("", [("a", "a")])
        assert found["members"]["P1"]["kind"] == "place"

    def test_a_scene_left_out_is_asked_again_then_taken_as_nobody(self):
        with patch.object(llm, "_generate_response", return_value="1|-") as asked:
            found = llm.find_cast("", [("a", "a"), ("b", "b")])
        assert asked.call_count == llm.CAST_TRIES
        assert found["scenes"] == [[], []]

    def test_a_provider_error_is_said(self):
        with patch.object(llm, "_generate_response", return_value="Error: quota"):
            with pytest.raises(llm.TermGenerationError, match="quota"):
                llm.find_cast("", [("a", "a")])


class TestFindingTheCastOfAVideo:
    def test_it_is_found_when_the_scenes_are_cut(self, task_root):
        task_id = a_video(task_root)
        listed = cast.members(task_id)
        assert [one["name"] for one in listed] == ["Maria", "the clock shop"]
        assert [one["id"] for one in listed] == ["maria", "the-clock-shop"]
        assert all(not one["approved"] and not one["file"] for one in listed)
        assert scene_casts(task_id) == [
            ["the-clock-shop"], ["maria", "the-clock-shop"], [], ["maria"], [], [],
            ["maria"], [], ["the-clock-shop"], []]

    def test_somebody_in_one_scene_only_is_left_out(self, task_root):
        task_id = a_video(task_root)
        assert "the brass clock" not in [one["name"] for one in cast.members(task_id)]
        assert scene_casts(task_id)[4] == []

    def test_it_is_not_looked_for_when_the_video_did_not_ask(self, task_root):
        with patch.object(llm, "find_cast") as asked:
            _run_to_the_checkpoint(task_root, "plain")
        asked.assert_not_called()
        assert cast.members("plain") == []

    def test_a_model_that_fails_does_not_stop_the_video(self, task_root):
        with patch.object(llm, "find_cast",
                          side_effect=llm.TermGenerationError("no answer")):
            _run_to_the_checkpoint(task_root, "failed",
                                   params=_params(consistent_cast=True))
        assert scene_manifest.load("failed")["scenes"]
        assert cast.members("failed") == []

    def test_finding_it_again_replaces_it(self, task_root):
        task_id = a_video(task_root)
        again = {"members": {"C1": {"kind": "character", "name": "Tom",
                                    "look": "a tall man, grey beard"}},
                 "scenes": [["C1"], ["C1"]] + [[]] * 8}
        with patch.object(llm, "find_cast", return_value=again):
            cast.find(task_id)
        assert [one["name"] for one in cast.members(task_id)] == ["Tom"]
        assert scene_casts(task_id)[:3] == [["tom"], ["tom"], []]

    def test_a_video_that_keeps_a_cast_stops_before_drawing(self):
        params = _params(consistent_cast=True)
        from app.services import task

        assert task.reviews_prompts_first(
            params, app_config={"review_prompts_before_images": False}) is True
        assert new_video.stop_stage(params, review_prompts=False) == "subtitle"


class TestChangingTheCast:
    def test_a_member_can_be_added_described_and_renamed(self, task_root):
        task_id = a_video(task_root)
        added = cast.add(task_id, kind="thing", name="The Red Kite",
                         description="a red diamond kite")
        assert added["id"] == "the-red-kite"
        cast.update(task_id, "the-red-kite", name="the kite", kind="thing")
        assert cast.members(task_id)[-1]["name"] == "the kite"

    def test_the_same_name_twice_is_refused(self, task_root):
        task_id = a_video(task_root)
        with pytest.raises(cast.CastError, match="already in the cast"):
            cast.add(task_id, kind="character", name="maria")

    def test_removing_a_member_takes_it_out_of_every_scene(self, task_root):
        task_id = a_video(task_root)
        cast.remove(task_id, "maria")
        assert all("maria" not in ids for ids in scene_casts(task_id))
        assert scene_casts(task_id)[1] == ["the-clock-shop"]

    def test_a_scene_says_who_it_shows_in_order(self, task_root):
        task_id = a_video(task_root)
        cast.set_for_scene(task_id, 2, ["the-clock-shop", "maria"])
        assert scene_casts(task_id)[2] == ["the-clock-shop", "maria"]
        cast.set_for_scene(task_id, 2, [])
        assert scene_casts(task_id)[2] == []

    def test_a_scene_cannot_show_somebody_not_in_the_cast(self, task_root):
        task_id = a_video(task_root)
        with pytest.raises(cast.CastError, match="no 'tom'"):
            cast.set_for_scene(task_id, 0, ["tom"])

    def test_a_scene_shows_three_at_most(self, task_root):
        task_id = a_video(task_root)
        for name in ("Ana", "Bo"):
            cast.add(task_id, kind="character", name=name, description="x")
        with pytest.raises(cast.CastError, match="at most 3"):
            cast.set_for_scene(task_id, 0, ["maria", "the-clock-shop", "ana", "bo"])

    def test_the_cast_of_a_scene_moves_with_it(self, task_root):
        task_id = a_video(task_root)
        scene_editor.reorder_scenes(task_id, [1, 0] + list(range(2, 10)))
        assert scene_casts(task_id)[:2] == [["maria", "the-clock-shop"],
                                            ["the-clock-shop"]]

    def test_there_is_nothing_to_approve_without_a_picture(self, task_root):
        task_id = a_video(task_root)
        with pytest.raises(cast.CastError, match="no picture yet"):
            cast.approve(task_id, "maria")


class TestThePicturesOfTheCast:
    @pytest.fixture
    def drawn(self, task_root):
        task_id = a_video(task_root)
        sent = []

        def request(endpoint, payload):
            sent.append(payload)
            return png(864, 1536, (len(sent) * 40, 10, 10)), ""

        with patch.object(material, "_openai_image_endpoint",
                          return_value=("http://image/v1/images/generations", "zimage-turbo")), \
                patch.object(material, "_request_openai_image", side_effect=request):
            yield task_id, sent

    def test_a_person_is_drawn_whole_and_standing_from_the_description(self, drawn):
        task_id, sent = drawn
        member = cast.draw(task_id, "maria")
        assert sent[0]["size"] == "1024x1536"
        assert "short black bob, green raincoat" in sent[0]["prompt"]
        assert "full-length" in sent[0]["prompt"]
        assert "references" not in sent[0]
        assert member["file"] and member["made"] == "drawn"
        assert member["approved"] is False

    def test_a_place_is_drawn_wide_and_empty(self, drawn):
        task_id, sent = drawn
        cast.draw(task_id, "the-clock-shop")
        assert sent[0]["size"] == "1536x1024"
        assert "deserted and quiet" in sent[0]["prompt"]
        assert "nobody" not in sent[0]["prompt"]

    def test_a_place_is_drawn_without_the_people_its_description_names(self, drawn):
        """Qwen draws whoever is named, even in "There're no people in the
        image": a barley field came back with reapers in it."""
        task_id, sent = drawn
        cast.update(task_id, "the-clock-shop", description=(
            "an ancient town gate of pale limestone, stone benches along the "
            "sides where elders sit, reapers with sickles, dusty ground. "
            "There're no people in the image"))
        clay = image_style.template_for_style("claymation")
        with patch.object(scene_editor, "_image_prompt_template", return_value=clay):
            cast.draw(task_id, "the-clock-shop")
        prompt = sent[0]["prompt"]
        assert "stone benches along the sides, dusty ground." in prompt
        for word in ("elders", "reapers", "people", "People"):
            assert word not in prompt
        assert "claymation stop-motion scene" in prompt

    def test_a_person_is_drawn_in_the_style(self, drawn):
        task_id, sent = drawn
        clay = image_style.template_for_style("claymation")
        with patch.object(scene_editor, "_image_prompt_template", return_value=clay):
            cast.draw(task_id, "maria")
        assert "plasticine figures with visible fingerprints" in sent[0]["prompt"]


@pytest.mark.parametrize("description, look", [
    ("a barley field, tall ripe stalks, reapers with sickles, warm sunlight",
     "a barley field, tall ripe stalks, warm sunlight"),
    ("stone benches along the sides where elders sit",
     "stone benches along the sides"),
    ("a clock shop, walls covered in clocks, a glass counter",
     "a clock shop, walls covered in clocks, a glass counter"),
    ("a crowd of villagers", ""),
    ("a stable. Nobody is in it.", "a stable."),
    ("a seashell beach, a mandolin on the sand", "a seashell beach, a mandolin on the sand"),
])
def test_a_place_look_names_no_one(description, look):
    assert cast.place_look(description) == look

    def test_a_person_in_claymation_stands_on_nothing_but_the_backdrop(self, drawn):
        """Claymation's sentences about water and sky drew clay waves at the
        feet of a person who should stand on plain grey, so a person is not
        told them even when the description mentions the sea."""
        task_id, sent = drawn
        cast.update(task_id, "maria", description="a sailor's daughter in a green "
                    "raincoat, a boat-shaped brooch, eyes the colour of the sea")
        clay = image_style.template_for_style("claymation")
        with patch.object(scene_editor, "_image_prompt_template", return_value=clay):
            cast.draw(task_id, "maria")
        prompt = sent[0]["prompt"]
        assert "claymation stop-motion scene" in prompt
        assert "plain, empty light grey backdrop" in prompt
        assert "clay waves" not in prompt and "painted backdrop" not in prompt

    def test_a_place_in_claymation_is_told_of_its_water(self, drawn):
        task_id, sent = drawn
        cast.update(task_id, "the-clock-shop",
                    description="a clock shop on the harbour, its window over the boats")
        clay = image_style.template_for_style("claymation")
        with patch.object(scene_editor, "_image_prompt_template", return_value=clay):
            cast.draw(task_id, "the-clock-shop")
        assert sent[0]["prompt"].endswith("in rounded clay waves.")

    def test_a_change_is_drawn_from_the_picture_it_has(self, drawn):
        task_id, sent = drawn
        first = cast.draw(task_id, "maria")["file"]
        cast.approve(task_id, "maria")
        changed = cast.draw(task_id, "maria", "make her hair grey")
        with open(cast.picture_path(task_id, first), "rb") as handle:
            assert sent[1]["references"] == [base64.b64encode(handle.read()).decode()]
        assert sent[1]["size"] == "864x1536"
        assert sent[1]["prompt"].startswith("Change Picture 1: make her hair grey.")
        assert changed["made"] == "changed" and changed["approved"] is False
        assert changed["earlier"] == [first]

    def test_an_earlier_picture_can_be_had_back(self, drawn):
        task_id, _sent = drawn
        first = cast.draw(task_id, "maria")["file"]
        second = cast.draw(task_id, "maria")["file"]
        back = cast.use_earlier(task_id, "maria", first)
        assert back["file"] == first and back["earlier"] == [second]

    def test_there_is_nothing_to_change_before_there_is_a_picture(self, drawn):
        task_id, _sent = drawn
        with pytest.raises(cast.CastError, match="draw one first"):
            cast.check_draw(task_id, "maria", "make her hair grey")

    def test_an_upload_is_a_picture_to_approve(self, task_root):
        task_id = a_video(task_root)
        member = cast.keep_upload(task_id, "maria", png(), "maria.png")
        assert member["made"] == "uploaded" and not member["approved"]
        assert cast.approve(task_id, "maria")["approved"] is True

    def test_only_its_own_picture_names_are_served(self, task_root):
        task_id = a_video(task_root)
        for name in ("../script.json", "maria.png", "x-0123456789ab.jpg"):
            with pytest.raises(cast.CastError):
                cast.picture_path(task_id, name)


class TestNothingIsDrawnBeforeTheCastIsApproved:
    def test_the_pictures_wait_for_the_cast_and_say_who(self, task_root):
        task_id = a_video(task_root)
        with pytest.raises(cast.CastError, match="Maria and the clock shop are not"):
            scene_regen_queue.enqueue_pending(task_id)
        assert scene_regen_queue.snapshot(task_id)["busy"] is False

    def test_once_approved_the_scenes_with_the_cast_are_drawn_last(self, task_root):
        task_id = a_video(task_root)
        approve_everyone(task_id)
        with patch.object(scene_regen_queue, "_ensure_worker"):
            result = scene_regen_queue.enqueue_pending(task_id)
        assert result["queued"] == 10
        with_cast = {scene["id"] for scene in scene_manifest.load(task_id)["scenes"]
                     if scene.get("cast")}
        anchors = [job["scene_id"] for job in result["jobs"]]
        assert set(anchors[-len(with_cast):]) == with_cast

    def test_a_scene_with_somebody_unapproved_cannot_be_drawn_alone(self, task_root):
        task_id = a_video(task_root)
        with pytest.raises(cast.CastError, match="Maria and the clock shop"):
            scene_editor.check_regenerate(task_id, 1)
        # Nobody in the cast in scene 3, and a photo does not use the cast.
        scene_editor.check_regenerate(task_id, 2)
        scene_editor.check_regenerate(task_id, 1, with_cast=False)

    def test_a_scene_is_drawn_with_its_cast_in_its_order(self, task_root):
        task_id = a_video(task_root)
        approve_everyone(task_id)
        scene = scene_manifest.load(task_id)["scenes"][1]
        found = cast.references_for(task_id, scene)
        assert [one["name"] for one in found] == ["Maria", "the clock shop"]
        assert base64.b64decode(found[0]["b64"])[:8] == b"\x89PNG\r\n\x1a\n"

    def test_the_pictures_reach_the_image_request(self, task_root):
        task_id = a_video(task_root)
        approve_everyone(task_id)
        clip = task_root / task_id / "drawn.mp4"
        clip.write_bytes(b"x")
        with patch.object(material, "download_videos", return_value=[str(clip)]) as made:
            scene_editor.regenerate_material(task_id, 1)
            scene_editor.regenerate_material(task_id, 2)
        with_cast, without = made.call_args_list
        assert [one["name"] for one in with_cast.kwargs["cast_references"]] == [
            "Maria", "the clock shop"]
        assert "cast_references" not in without.kwargs

    def test_the_timeline_says_how_far_the_cast_is(self, task_root):
        task_id = a_video(task_root)
        cast.keep_upload(task_id, "maria", png(), "m.png")
        cast.approve(task_id, "maria")
        summary = scene_editor.describe(task_id)["cast"]
        assert (summary["approved"], summary["waiting"], summary["ready"]) == (
            1, ["the clock shop"], False)
        assert [one["scenes"] for one in summary["members"]] == [[1, 3, 6], [0, 1, 8]]
        assert "available" not in summary, "the timeline does not wait on the image server"
        assert scene_editor.describe(task_id)["scenes"][1]["cast"] == ["maria", "the-clock-shop"]


class TestTheQueue:
    """The cast's pictures and the finding of it share the one queue with the
    scenes: they are on the same card."""

    @pytest.fixture(autouse=True)
    def no_worker(self):
        with patch.object(scene_regen_queue, "_ensure_worker"):
            yield

    def test_a_members_picture_is_queued_as_a_job_of_its_own(self, task_root):
        task_id = a_video(task_root)
        job = scene_regen_queue.enqueue_cast(task_id, "maria")
        assert (job["kind"], job["scene_id"], job["keyword"]) == ("cast", "maria", "Maria")
        with pytest.raises(scene_regen_queue.SceneError, match="already being drawn"):
            scene_regen_queue.enqueue_cast(task_id, "maria")

    def test_the_instruction_travels_with_it(self, task_root):
        task_id = a_video(task_root)
        cast.keep_upload(task_id, "maria", png(), "m.png")
        job = scene_regen_queue.enqueue_cast(task_id, "maria", "make her hair grey")
        assert job["direction"] == "make her hair grey"

    def test_finding_it_again_waits_for_the_pictures_being_drawn(self, task_root):
        task_id = a_video(task_root)
        scene_regen_queue.enqueue_cast(task_id, "maria")
        with pytest.raises(scene_regen_queue.SceneError, match="replaces them"):
            scene_regen_queue.enqueue_cast_find(task_id)

    def test_the_pictures_wait_while_the_cast_is_being_drawn(self, task_root):
        task_id = a_video(task_root)
        approve_everyone(task_id)
        scene_regen_queue.enqueue_cast(task_id, "maria")
        with pytest.raises(scene_regen_queue.SceneError, match="still being drawn"):
            scene_regen_queue.enqueue_pending(task_id)

    def test_a_drawn_picture_is_said_and_a_failure_kept_in_its_words(self, task_root):
        task_id = a_video(task_root)
        drawn = scene_regen_queue._Job(task_id=task_id, index=-1, keyword="Maria",
                                       image_style=None, anchor="maria",
                                       kind=scene_regen_queue.CAST)
        with patch.object(cast, "draw", return_value={"file": "maria-0123456789ab.png"}):
            scene_regen_queue._run_cast(drawn)
        assert (drawn.state, drawn.material) == ("done", "maria-0123456789ab.png")
        failed = scene_regen_queue._Job(task_id=task_id, index=-1, keyword="Maria",
                                        image_style=None, anchor="maria",
                                        kind=scene_regen_queue.CAST)
        with patch.object(cast, "draw", side_effect=cast.CastError("the server said no")):
            scene_regen_queue._run_cast(failed)
        assert (failed.state, failed.error) == ("failed", "the server said no")

    def test_finding_says_who_it_found(self, task_root):
        task_id = a_video(task_root)
        job = scene_regen_queue._Job(task_id=task_id, index=-1, keyword="",
                                     image_style=None, anchor="",
                                     kind=scene_regen_queue.CAST_FIND)
        with patch.object(llm, "find_cast", return_value=FOUND):
            scene_regen_queue._run_cast(job)
        assert job.state == "done"
        assert job.prompt == "2 found: Maria, the clock shop"


class TestTheRequest:
    """What the image server is sent, and what it has to say back."""

    @pytest.fixture(autouse=True)
    def endpoint(self):
        with patch.dict(config.app, {"openai_image_base_url": "http://127.0.0.1:8730/v1",
                                     "openai_image_model": "zimage-turbo",
                                     "openai_image_api_keys": []}):
            config.app.pop("openai_image_prompt_template", None)
            config.app.pop("openai_image_size", None)
            yield

    REFERENCES = [
        {"name": "Maria", "kind": "character", "b64": "AAAA"},
        {"name": "the clock shop", "kind": "place", "b64": "BBBB"},
    ]

    def answer(self, **extra):
        body = {"data": [{"b64_json": base64.b64encode(png(64, 64)).decode()}], **extra}
        return type("Response", (), {"status_code": 200, "json": lambda self: body,
                                     "close": lambda self: None})()

    def test_the_pictures_go_with_an_instruction_that_names_them(self, tmp_path):
        with patch.object(material.requests, "post",
                          return_value=self.answer(references=2)) as post:
            items = material.generate_images_openai(
                "a woman winding a clock", 5, save_dir=str(tmp_path),
                references=self.REFERENCES)
        assert len(items) == 1
        sent = post.call_args.kwargs["json"]
        assert sent["references"] == ["AAAA", "BBBB"]
        prompt = sent["prompt"]
        assert prompt.startswith("Picture 1 is Maria. Picture 2 is the clock shop, a place.")
        assert "a woman winding a clock" in prompt
        assert ("Maria looks exactly as in Picture 1: the same face, hair, body and "
                "clothes, and whatever else Picture 1 shows them wearing") in prompt
        assert "glasses" not in prompt, "named, they are drawn on those who have none"
        assert ("the scene takes place in the clock shop, which looks exactly as "
                "Picture 2 shows it") in prompt
        assert "follow the pictures" in prompt
        # The first one also puts the reference model together: minutes.
        assert post.call_args.kwargs["timeout"] == material.OPENAI_IMAGE_REFERENCES_TIMEOUT

    def test_a_server_that_ignored_them_is_caught(self, tmp_path):
        with patch.object(material.requests, "post", return_value=self.answer()):
            items = material.generate_images_openai(
                "a woman winding a clock", 5, save_dir=str(tmp_path),
                references=self.REFERENCES)
        assert items == []
        assert "ignored the reference pictures" in material.last_failure("openai_image")

    def test_without_the_cast_the_request_is_what_it_was(self, tmp_path):
        with patch.object(material.requests, "post", return_value=self.answer()) as post:
            material.generate_images_openai("a clock", 5, save_dir=str(tmp_path))
        sent = post.call_args.kwargs["json"]
        assert "references" not in sent and sent["prompt"] == "a clock"
        assert post.call_args.kwargs["timeout"] == material.OPENAI_IMAGE_REQUEST_TIMEOUT

    def test_a_photo_and_the_cast_together_are_refused(self, tmp_path):
        with pytest.raises(ValueError, match="not both"):
            material.generate_images_openai(
                "a clock", 5, save_dir=str(tmp_path), reference_image="CCCC",
                references=self.REFERENCES)

    def test_only_the_local_image_server_draws_with_them(self):
        with pytest.raises(ValueError, match="only openai_image"):
            material.download_videos(
                "t", ["a clock"], source="pexels", cast_references=self.REFERENCES)


class TestAskingTheImageServer:
    @pytest.fixture(autouse=True)
    def configured(self):
        with patch.dict(config.app, {"openai_image_base_url": "http://127.0.0.1:8730/v1",
                                     "openai_image_model": "zimage-turbo"}):
            yield

    def ask(self, health):
        import requests as http

        answer = type("Response", (), {"status_code": 200, "json": lambda self: health})()
        with patch.object(http, "get", return_value=answer) as got:
            told = ASK_THE_IMAGE_SERVER()
        assert got.call_args.args[0] == "http://127.0.0.1:8730/health"
        return told

    def test_a_server_that_draws_with_references_says_so(self):
        told = self.ask({"withReferences": {"zimage-turbo": "qwen-image-edit-2511"}})
        assert told == {"ok": True, "reason": "", "model": "qwen-image-edit-2511"}

    def test_a_server_started_before_it_could_is_told_to_start_again(self):
        told = self.ask({"ok": True, "models": ["zimage-turbo"]})
        assert told["ok"] is False and "start it again" in told["reason"]


class TestAScenePlanNamesItsCast:
    PLAN = {
        "subject": "Clocks",
        "cast": [
            {"id": "maria", "kind": "character", "name": "Maria",
             "look": "a woman in her thirties, short black bob, green raincoat"},
            {"id": "shop", "kind": "place", "name": "the clock shop",
             "look": "a narrow shop full of clocks"},
        ],
        "scenes": [
            {"narration": "Maria opened the shop.", "prompt": "a woman unlocking a door",
             "cast": ["maria", "shop"]},
            {"narration": "Nobody came.", "prompt": "an empty street"},
            {"narration": "She waited.", "prompt": "a woman at a counter", "cast": "maria"},
        ],
    }

    def parsed(self, **changes):
        plan = json.loads(json.dumps(self.PLAN))
        plan.update(changes)
        return scene_plan.parse(json.dumps(plan))

    def test_the_cast_and_who_each_scene_shows_are_read(self):
        plan = self.parsed()
        assert [one["id"] for one in plan["cast"]] == ["maria", "shop"]
        assert [scene["cast"] for scene in plan["scenes"]] == [["maria", "shop"], [], ["maria"]]
        stored = scene_plan.stored(plan)
        assert stored[0]["cast"] == ["maria", "shop"] and "cast" not in stored[1]

    def test_the_report_says_who_is_where(self):
        assert "cast: Maria (character) in scenes 1, 3" in scene_plan.report(self.parsed())

    @pytest.mark.parametrize("change, said", [
        ({"cast": [{"id": "Maria Lopez", "name": "Maria", "look": "x"}]}, "lower-case"),
        ({"cast": [{"id": "maria", "name": "Maria"}]}, "needs a name and a look"),
        ({"cast": [{"id": "maria", "kind": "person", "name": "M", "look": "x"}]}, "kind"),
    ])
    def test_a_cast_it_cannot_use_is_refused_by_name(self, change, said):
        with pytest.raises(scene_plan.ScenePlanError, match=said):
            self.parsed(**change)

    @pytest.mark.parametrize("member_id", ["all", "find", "pictures"])
    def test_any_word_is_an_id_even_a_word_the_routes_use(self, member_id):
        """Plans made elsewhere (the Video Idea Lab) name ids after the members,
        and somebody may be called All. A refusal here would refuse the plan."""
        cast_list = [{"id": member_id, "kind": "character", "name": member_id.title(),
                      "look": "a broad-shouldered man of about forty, a grey tunic"}]
        scenes = json.loads(json.dumps(self.PLAN["scenes"]))
        scenes[0]["cast"] = [member_id]
        scenes[2].pop("cast")
        plan = self.parsed(cast=cast_list, scenes=scenes)
        assert plan["scenes"][0]["cast"] == [member_id]

    def test_a_scene_that_shows_somebody_not_in_it_is_refused(self):
        scenes = json.loads(json.dumps(self.PLAN["scenes"]))
        scenes[1]["cast"] = ["tom"]
        with pytest.raises(scene_plan.ScenePlanError, match="scene 2 shows 'tom'"):
            self.parsed(scenes=scenes)

    def test_a_scene_from_a_photo_does_not_also_use_the_cast(self):
        scenes = json.loads(json.dumps(self.PLAN["scenes"]))
        scenes[0].update(image="photo", photo_name="Maria Lopez")
        with pytest.raises(scene_plan.ScenePlanError, match="one or the other"):
            self.parsed(scenes=scenes)

    def test_the_new_video_takes_the_plans_cast(self, saved):  # noqa: F811
        params = new_video.build_params({"scene_plan": json.dumps(self.PLAN)})
        assert [one["id"] for one in params.cast_plan] == ["maria", "shop"]

    def test_the_plans_cast_is_kept_when_the_scenes_are_cut(self, task_root):
        _run_to_the_checkpoint(task_root, "planned")
        plan = self.parsed()
        planned = scene_plan.stored(plan)
        planned += [{"narration": "", "photo": None}] * 7
        cast.keep_planned("planned", plan["cast"], planned)
        assert [one["name"] for one in cast.members("planned")] == ["Maria", "the clock shop"]
        assert scene_casts("planned")[:3] == [["maria", "shop"], [], ["maria"]]


class TestTheForm:
    def test_it_is_offered_for_the_local_image_server_and_on_by_default(self, saved):  # noqa: F811
        form = new_video.form()
        field = _fields(form)["consistent_cast"]
        assert field["kind"] == "bool"
        # Google's models draw with the cast's pictures too.
        assert field["show"] == {"video_source": ["openai_image", "google_image"]}
        assert form["values"]["consistent_cast"] is True
        # On by default, and the editor shows the cast before anything is
        # drawn: behind "More settings", where the first screen stays short.
        assert "consistent_cast" in new_video.ADVANCED_FIELDS

    def test_the_choice_goes_onto_the_video(self, saved):  # noqa: F811
        assert new_video.build_params({"video_subject": "cats"}).consistent_cast is True
        assert new_video.build_params(
            {"video_subject": "cats", "consistent_cast": False}).consistent_cast is False

    def test_a_source_that_cannot_draw_with_references_does_not_keep_one(self, saved):  # noqa: F811
        params = new_video.build_params(
            {"video_subject": "cats", "video_source": "codex_image"})
        assert params.consistent_cast is False

    def test_it_is_remembered(self, saved):  # noqa: F811
        choices = {"video_subject": "cats", "consistent_cast": False}
        new_video.remember(choices, new_video.build_params(choices))
        assert saved["written"]["ui"]["consistent_cast"] is False

    def test_the_request_and_an_old_video_know_it(self):
        assert NewVideoRequest(consistent_cast=True).consistent_cast is True
        assert VideoParams(video_subject="x").consistent_cast is False


class TestThePage:
    """The editor: a Cast window, a banner that waits for it, and a scene's
    panel that says who is in the picture."""

    from pathlib import Path as _Path

    PAGE = _Path(__file__).resolve().parents[2] / "resource/public/editor"
    JS = (PAGE / "editor.js").read_text(encoding="utf-8").replace("\r\n", "\n")
    CAST_JS = (PAGE / "editor-cast.js").read_text(encoding="utf-8").replace("\r\n", "\n")
    HTML = (PAGE / "index.html").read_text(encoding="utf-8").replace("\r\n", "\n")

    def body(self, source, name):
        for opener in (f"\nasync function {name}(", f"\nfunction {name}("):
            if opener in source:
                return source.split(opener)[1].split("\n}\n")[0]
        raise AssertionError(name)

    def test_its_script_is_loaded_before_the_editor(self):
        assert self.HTML.index('src="editor-cast.js"') < self.HTML.index('src="editor.js"')

    def test_every_element_it_looks_up_is_on_the_page(self):
        import re

        for name in set(re.findall(r'castEl\("([a-z-]+)"\)', self.CAST_JS)) | {
                "cast-add-character", "cast-add-place", "cast-add-thing"}:
            assert f'id="{name}"' in self.HTML, name

    def test_the_banner_waits_for_the_cast(self):
        body = self.body(self.JS, "drawApprove")
        gate = body.index("const gate = castGate();")
        assert gate < body.index("const queued =")
        assert "ui.approveDraw.disabled = true;" in body[gate:]

    def test_the_gate_is_only_for_a_cast_not_yet_approved(self):
        body = self.body(self.CAST_JS, "castGate")
        assert "members.filter((member) => !member.approved)" in body
        assert "if (!castOffered() || !waiting.length) return null;" in body

    def test_a_scene_panel_says_who_is_in_the_picture(self):
        assert "ui.inspBody.appendChild(castBox(scene, keyword.input));" in self.body(
            self.JS, "drawInspector")
        assert "`${scenePath(scene.index)}/cast`" in self.body(self.CAST_JS, "castSetScene")

    def test_its_jobs_in_the_queue_are_not_called_deleted_scenes(self):
        body = self.body(self.JS, "drawQueue")
        assert 'job.kind === "cast_find" ? "The cast"' in body
        assert "const at = voiced || ofCast ? null : jobScene(job);" in body

    def test_a_picture_drawn_while_typing_does_not_throw_the_typing_away(self):
        body = self.body(self.CAST_JS, "castRefreshed")
        assert "castView.stale = true;" in body
        assert "castRefreshed();" in self.body(self.JS, "refresh")

    def test_finding_it_again_asks_twice_when_there_is_something_to_lose(self):
        body = self.body(self.CAST_JS, "castFind")
        assert 'castArmed("find", go);' in body
        assert "if (!members.length) return go();" in body

    def test_it_is_offered_only_where_it_can_be_drawn(self):
        assert 'state.videoSource === "openai_image"' in self.body(self.CAST_JS, "castOffered")
        assert "ui.castToggle.hidden = !castOffered();" in self.JS


class TestTheRoutes:
    """A member may be called anything: "find" and "pictures" are words the
    routes under /cast use, and must still reach the member."""

    @pytest.fixture
    def client(self):
        from fastapi.testclient import TestClient

        from app import asgi

        return TestClient(asgi.app)

    def test_a_member_called_find_is_a_member_and_finding_is_still_finding(
            self, task_root, client):
        task_id = a_video(task_root)
        assert cast.add(task_id, kind="character", name="Find")["id"] == "find"
        renamed = client.put(f"/api/v1/tasks/{task_id}/cast/find",
                             json={"description": "a tall woman, a red coat"})
        assert renamed.status_code == 200, renamed.text
        assert renamed.json()["data"]["description"] == "a tall woman, a red coat"
        with patch.object(scene_regen_queue, "_ensure_worker"):
            found = client.post(f"/api/v1/tasks/{task_id}/cast/find")
        assert found.status_code == 200, found.text
        assert found.json()["data"]["kind"] == "cast_find"

    def test_a_member_called_pictures_has_its_picture_served(self, task_root, client):
        task_id = a_video(task_root)
        cast.add(task_id, kind="thing", name="Pictures")
        member = cast.keep_upload(task_id, "pictures", png(), "p.png")
        got = client.get(f"/api/v1/tasks/{task_id}/cast/pictures/{member['file']}")
        assert got.status_code == 200
        assert got.content[:8] == b"\x89PNG\r\n\x1a\n"
        gone = client.delete(f"/api/v1/tasks/{task_id}/cast/pictures")
        assert gone.status_code == 200, gone.text
        assert "pictures" not in [one["id"] for one in cast.members(task_id)]


class TestTheManifestKeepsIt:
    def test_ids_are_kept_cleaned_and_cut_at_three(self, task_root):
        task_id = a_video(task_root)
        scenes = scene_manifest.load(task_id)["scenes"]
        scenes[0]["cast"] = ["maria", "Bad Id", "maria", "a", "b", "c"]
        scene_manifest.save_scenes(task_id, scenes)
        assert scene_casts(task_id)[0] == ["maria", "a", "b"]
