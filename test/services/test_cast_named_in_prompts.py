"""A prompt names the cast, it does not describe it.

``@maria unlocking the door of @shop`` says what happens in the picture; what
Maria and the shop look like is written once, in the cast. Before this, every
prompt repeated each member's description word for word (a hundred words of
hair and tunics before anything happened), the copies went stale the moment a
description was changed in the cast, and nothing noticed a prompt that showed
"the huge wooden ship" in a scene drawn without the ship's picture.

What is held here:

* a name is written out when the picture is drawn: the member's name where
  its picture goes with the request, its description where it does not;
* naming a member in a prompt puts it in the picture, and taking it off by
  hand keeps it off;
* a member that leaves the cast leaves its description behind in the prompts;
* prompts that describe the cast in the cast's words can be turned into ones
  that name it, in one step that can be undone;
* the scenes can be checked against the cast: what the language model finds
  is proposed, and nothing changes until it is accepted;
* a scene plan names its cast in its prompts.
"""

import json
from unittest.mock import patch

import pytest

from app.services import (
    cast,
    edit_history,
    llm,
    material,
    scene_editor,
    scene_manifest,
    scene_plan,
    scene_regen_queue,
)

from test.services.test_cast import (  # noqa: F401 - fixtures and helpers
    a_video,
    approve_everyone,
    idle_and_answering,
    scene_casts,
)
from test.services.test_new_video import saved  # noqa: F401 - fixture
from test.services.test_prompt_review_before_drawing import (  # noqa: F401
    no_cross_post,
    task_root,
)

MARIA = "a woman in her thirties, short black bob, green raincoat"
SHOP = "a narrow shop full of clocks, dark wood panelling"
CAST = [
    {"id": "maria", "kind": "character", "name": "Maria", "description": MARIA},
    {"id": "the-clock-shop", "kind": "place", "name": "the clock shop",
     "description": SHOP},
]


def prompts(task_id):
    return [scene.get("keyword", "") for scene in scene_manifest.load(task_id)["scenes"]]


def write(task_id, index, prompt):
    return scene_editor.update_scene(task_id, index, keyword=prompt)


class TestWritingANameOut:
    def test_the_name_where_the_picture_goes_and_the_look_where_it_does_not(self):
        prompt = "@maria unlocking the door of @the-clock-shop at dawn"
        assert cast.written_out(prompt, CAST, ["maria", "the-clock-shop"]) == (
            "Maria unlocking the door of the clock shop at dawn")
        assert cast.written_out(prompt, CAST, ["maria"]) == (
            f"Maria unlocking the door of {SHOP} at dawn")

    def test_a_description_that_opens_the_prompt_opens_it_as_a_sentence(self):
        assert cast.written_out("@maria at the counter", CAST) == (
            f"A woman in her thirties, short black bob, green raincoat at the counter")

    def test_a_prompt_that_names_nobody_is_sent_as_it_is(self):
        plain = "an empty street, write to a@b.com"
        assert cast.written_out(plain, CAST) == plain
        assert cast.written_out("@tom waving", CAST) == "@tom waving"

    def test_what_follows_a_name_stays(self):
        assert cast.named_in("@maria's hand, then @the-clock-shop-window.",
                             {"maria", "the-clock-shop"}) == ["maria", "the-clock-shop"]
        assert cast.written_out("@maria's hand", CAST, ["maria"]) == "Maria's hand"
        assert cast.written_out("@Maria, smiling", CAST, ["maria"]) == "Maria, smiling"

    def test_the_longest_id_is_the_one_meant(self):
        both = CAST + [{"id": "maria-2", "kind": "character", "name": "Maria's twin",
                        "description": "x"}]
        assert cast.named_in("@maria-2 and @maria", {one["id"] for one in both}) == [
            "maria-2", "maria"]

    def test_names_come_back_as_mentions_after_a_rewrite(self):
        rewritten = "Maria, smiling, by the door of the clock shop. A marianne flag."
        assert cast.relinked(rewritten, CAST, ["maria", "the-clock-shop"]) == (
            "@maria, smiling, by the door of @the-clock-shop. A marianne flag.")
        assert cast.relinked(rewritten, CAST, ["maria"]).startswith(
            "@maria, smiling, by the door of the clock shop")


class TestNamingPutsThemInThePicture:
    def test_a_member_newly_named_is_in_the_picture(self, task_root):
        task_id = a_video(task_root)
        assert scene_casts(task_id)[2] == []
        write(task_id, 2, "@maria waiting at the counter of @the-clock-shop")
        assert scene_casts(task_id)[2] == ["maria", "the-clock-shop"]

    def test_one_taken_off_by_hand_stays_off(self, task_root):
        task_id = a_video(task_root)
        write(task_id, 2, "@maria waiting at the counter")
        cast.set_for_scene(task_id, 2, [])
        write(task_id, 2, "@maria waiting at the counter, tired")
        assert scene_casts(task_id)[2] == []

    def test_a_fourth_is_named_but_not_pictured(self, task_root):
        task_id = a_video(task_root)
        for name in ("Ana", "Bo"):
            cast.add(task_id, kind="character", name=name, description=f"{name}, a child")
        write(task_id, 2, "@maria, @ana and @bo outside @the-clock-shop")
        assert scene_casts(task_id)[2] == ["maria", "ana", "bo"]

    def test_the_picture_is_drawn_from_names_and_the_prompt_keeps_its_mentions(
            self, task_root):
        task_id = a_video(task_root)
        approve_everyone(task_id)
        write(task_id, 2, "@maria waiting at the counter of @the-clock-shop")
        cast.set_for_scene(task_id, 2, ["maria"])
        clip = task_root / task_id / "drawn.mp4"
        clip.write_bytes(b"x")
        with patch.object(material, "download_videos", return_value=[str(clip)]) as made:
            scene_editor.regenerate_material(task_id, 2)
        asked = made.call_args.kwargs
        assert asked["search_terms"] == [f"Maria waiting at the counter of {SHOP}"]
        assert [one["id"] for one in asked["cast_references"]] == ["maria"]
        assert prompts(task_id)[2] == "@maria waiting at the counter of @the-clock-shop"

    def test_a_prompt_changed_as_it_is_drawn_is_drawn_with_who_it_names(self, task_root):
        task_id = a_video(task_root)
        approve_everyone(task_id)
        clip = task_root / task_id / "drawn.mp4"
        clip.write_bytes(b"x")
        with patch.object(material, "download_videos", return_value=[str(clip)]) as made:
            scene_editor.regenerate_material(task_id, 2, keyword="@maria at the door")
        asked = made.call_args.kwargs
        assert asked["search_terms"] == ["Maria at the door"]
        assert [one["name"] for one in asked["cast_references"]] == ["Maria"]
        assert scene_casts(task_id)[2] == ["maria"]

    def test_a_model_shown_no_pictures_reads_the_cast_s_words(self, task_root):
        task_id = a_video(task_root)
        assert cast.in_words(task_id, "@maria at the door") == (
            f"A woman in her thirties, short black bob, green raincoat at the door")


class TestLeavingTheCast:
    def test_a_member_removed_leaves_its_description_in_the_prompts(self, task_root):
        task_id = a_video(task_root)
        write(task_id, 2, "the hand of @maria on the door of @the-clock-shop")
        cast.remove(task_id, "maria")
        assert prompts(task_id)[2] == f"the hand of {MARIA} on the door of @the-clock-shop"
        assert scene_casts(task_id)[2] == ["the-clock-shop"]

    def test_a_cast_found_again_leaves_no_name_that_names_nobody(self, task_root):
        task_id = a_video(task_root)
        write(task_id, 2, "@maria at the door")
        again = {"members": {"C1": {"kind": "character", "name": "Tom",
                                    "look": "a tall man, grey beard"}},
                 "scenes": [["C1"], ["C1"]] + [[]] * 8}
        with patch.object(llm, "find_cast", return_value=again) as asked:
            cast.find(task_id)
        # The model read what she looks like, not a name it never heard.
        assert asked.call_args.args[1][2][1].startswith("A woman in her thirties")
        assert prompts(task_id)[2].startswith("A woman in her thirties")
        assert "@" not in prompts(task_id)[2]


class TestNamingTheCastInPromptsThatDescribeIt:
    def test_the_cast_s_own_words_become_its_name(self, task_root):
        task_id = a_video(task_root)
        write(task_id, 1, f"{MARIA.capitalize()} unlocking the door of {SHOP} at dawn")
        write(task_id, 3, "a woman at a counter")
        before = scene_casts(task_id)
        assert scene_editor.describe(task_id)["cast"]["pasted"] == 1
        assert cast.name_in_prompts(task_id) == {"scenes": 1}
        assert prompts(task_id)[1] == "@maria unlocking the door of @the-clock-shop at dawn"
        assert prompts(task_id)[3] == "a woman at a counter"
        assert scene_casts(task_id) == before, "who is in each picture does not change"
        assert scene_editor.describe(task_id)["cast"]["pasted"] == 0

    def test_the_look_the_plan_gave_is_found_after_the_description_changed(self, task_root):
        task_id = a_video(task_root)
        write(task_id, 1, f"{MARIA} at the door")
        cast.update(task_id, "maria", description="a woman in her sixties, grey bun")
        with patch.object(cast, "_plan_looks", return_value={"maria": MARIA}):
            cast.name_in_prompts(task_id)
        assert prompts(task_id)[1] == "@maria at the door"
        assert cast.in_words(task_id, prompts(task_id)[1]).startswith(
            "A woman in her sixties")

    def test_it_is_one_step_that_can_be_undone(self, task_root):
        task_id = a_video(task_root)
        long = f"{MARIA} at the door"
        write(task_id, 1, long)
        cast.name_in_prompts(task_id)
        assert edit_history.state(task_id)["undo_label"] == "Name the cast in the prompts"
        scene_editor.undo(task_id)
        assert prompts(task_id)[1] == long

    def test_a_short_description_is_not_looked_for(self, task_root):
        task_id = a_video(task_root)
        cast.update(task_id, "maria", description="a woman")
        write(task_id, 1, "a woman at the door")
        assert cast.name_in_prompts(task_id) == {"scenes": 0}


class TestReadingTheCheck:
    """``llm.check_cast``: lines, a chunk at a time, like finding the cast."""

    LIST = [{"key": "M1", "kind": "character", "name": "Maria", "look": MARIA},
            {"key": "M2", "kind": "place", "name": "the clock shop", "look": SHOP}]

    def test_each_scene_s_members_and_the_words_that_stand_for_them(self):
        reply = ("1|M2|a narrow shop of clocks\n1|M1|the woman in the raincoat\n"
                 "2|-\n3|M9|somebody\n3|M1|")
        with patch.object(llm, "_generate_response", return_value=reply) as asked:
            found = llm.check_cast("clocks", self.LIST,
                                   [("one", "a"), ("two", "b"), ("three", "the shop c")])
        assert found == [[("M2", "a narrow shop of clocks"),
                          ("M1", "the woman in the raincoat")], [], [("M1", "")]]
        request = asked.call_args.args[0]
        assert "M1 = Maria (character: a woman in her thirties" in request
        assert "3. the shop c" in request

    def test_a_scene_left_out_is_asked_again_then_taken_as_nobody(self):
        with patch.object(llm, "_generate_response", return_value="1|-") as asked:
            found = llm.check_cast("", self.LIST, [("a", "a"), ("b", "b")])
        assert asked.call_count == llm.CAST_TRIES
        assert found == [[], []]

    def test_a_provider_error_is_said(self):
        with patch.object(llm, "_generate_response", return_value="Error: quota"):
            with pytest.raises(llm.TermGenerationError, match="quota"):
                llm.check_cast("", self.LIST, [("a", "a")])


class TestCheckingTheScenes:
    def checked(self, task_id, answer):
        full = answer + [[]] * (10 - len(answer))
        with patch.object(llm, "check_cast", return_value=full) as asked:
            found = cast.check(task_id)["proposals"]
        return found, asked

    def test_what_it_finds_is_proposed_and_changes_nothing(self, task_root):
        task_id = a_video(task_root)
        write(task_id, 2, "A tired woman behind the counter of the little clock shop")
        before = (prompts(task_id), scene_casts(task_id))
        found, asked = self.checked(task_id, [
            [], [], [("M1", "a tired woman"), ("M2", "the little clock shop")]])
        assert [(one["index"], one["member"], one["quote"], one["pictured"])
                for one in found] == [
            (2, "maria", "A tired woman", True),
            (2, "the-clock-shop", "the little clock shop", True)]
        assert (prompts(task_id), scene_casts(task_id)) == before
        assert scene_editor.describe(task_id)["cast"]["proposals"] == found
        # The model was shown the cast under keys of its own.
        assert [one["key"] for one in asked.call_args.args[1]] == ["M1", "M2"]

    def test_a_member_the_prompt_names_is_shown_as_settled(self, task_root):
        task_id = a_video(task_root)
        write(task_id, 2, "@maria behind the counter of the little clock shop")
        found, asked = self.checked(task_id, [[], [], [("M1", "maria")]])
        assert asked.call_args.args[2][2][1] == (
            "Maria behind the counter of the little clock shop")
        assert found == [], "she is named already"

    def test_words_that_are_not_in_the_prompt_are_not_believed(self, task_root):
        task_id = a_video(task_root)
        write(task_id, 2, "a tired woman behind a counter")
        found, _ = self.checked(task_id, [
            [], [], [("M1", "an old woman"), ("M2", "a shop that is not there"),
                     ("M2", "")]])
        assert found == [], "the model has to point at words of the prompt"

    def test_words_that_name_somebody_else_are_not_believed(self, task_root):
        task_id = a_video(task_root)
        write(task_id, 2, "@maria at the door of the clock shop, keys in hand")
        cast.set_for_scene(task_id, 2, [])
        found, _ = self.checked(task_id, [
            [], [], [("M2", "Maria at the door"), ("M1", "keys in hand")]])
        assert found == []

    def test_the_article_goes_with_the_words(self, task_root):
        task_id = a_video(task_root)
        write(task_id, 2, "rain over the little old shop, seen from a hill")
        found, _ = self.checked(task_id, [[], [], [("M2", "little old shop")]])
        assert found[0]["quote"] == "the little old shop"
        cast.accept(task_id)
        assert prompts(task_id)[2] == "rain over @the-clock-shop, seen from a hill"

    def test_accepting_names_the_member_and_puts_it_in_the_picture(self, task_root):
        task_id = a_video(task_root)
        write(task_id, 2, "A tired woman behind the counter of the little clock shop")
        found, _ = self.checked(task_id, [
            [], [], [("M1", "a tired woman"), ("M2", "the little clock shop")]])
        done = cast.accept(task_id, [{"scene": found[0]["scene"], "member": "maria"}])
        assert done["accepted"] == 1
        assert prompts(task_id)[2] == "@maria behind the counter of the little clock shop"
        assert scene_casts(task_id)[2] == ["maria"]
        assert [one["member"] for one in done["proposals"]] == ["the-clock-shop"]
        assert edit_history.state(task_id)["undo_label"] == "Add Maria to scene 3"
        cast.accept(task_id)
        assert prompts(task_id)[2] == "@maria behind the counter of @the-clock-shop"
        assert scene_casts(task_id)[2] == ["maria", "the-clock-shop"]
        assert cast.proposals(task_id) == []

    def test_a_picture_already_drawn_with_three_gets_the_name_only(self, task_root):
        task_id = a_video(task_root)
        for name in ("Ana", "Bo"):
            cast.add(task_id, kind="character", name=name, description=f"{name}, a child")
        write(task_id, 2, "three people outside the little clock shop")
        cast.set_for_scene(task_id, 2, ["maria", "ana", "bo"])
        found, _ = self.checked(task_id, [[], [], [("M2", "the little clock shop")]])
        assert found[0]["pictured"] is False
        cast.accept(task_id)
        assert prompts(task_id)[2] == "three people outside @the-clock-shop"
        assert scene_casts(task_id)[2] == ["maria", "ana", "bo"]

    def test_dismissing_forgets_it(self, task_root):
        task_id = a_video(task_root)
        write(task_id, 2, "a tired woman in the little clock shop")
        found, _ = self.checked(task_id, [
            [], [], [("M1", "a tired woman"), ("M2", "the little clock shop")]])
        left = cast.dismiss(task_id, [{"scene": found[0]["scene"], "member": "maria"}])
        assert [one["member"] for one in left["proposals"]] == ["the-clock-shop"]
        assert cast.dismiss(task_id)["proposals"] == []
        assert prompts(task_id)[2] == "a tired woman in the little clock shop"

    def test_a_proposal_about_a_prompt_since_rewritten_is_not_shown(self, task_root):
        task_id = a_video(task_root)
        write(task_id, 2, "a tired woman at a counter")
        cast.set_for_scene(task_id, 2, ["maria"])
        found, _ = self.checked(task_id, [[], [], [("M1", "a tired woman")]])
        assert len(found) == 1
        write(task_id, 2, "an empty counter")
        assert cast.proposals(task_id) == []

    def test_a_model_that_fails_is_said(self, task_root):
        task_id = a_video(task_root)
        with patch.object(llm, "check_cast",
                          side_effect=llm.TermGenerationError("no answer")):
            with pytest.raises(cast.CastError, match="could not be checked: no answer"):
                cast.check(task_id)


class TestTheQueueAndTheRoutes:
    @pytest.fixture(autouse=True)
    def no_worker(self):
        with patch.object(scene_regen_queue, "_ensure_worker"):
            yield

    @pytest.fixture
    def client(self):
        from fastapi.testclient import TestClient

        from app import asgi

        return TestClient(asgi.app)

    def test_the_check_is_queued_once(self, task_root):
        task_id = a_video(task_root)
        assert scene_regen_queue.enqueue_cast_check(task_id)["kind"] == "cast_check"
        with pytest.raises(scene_regen_queue.SceneError, match="already being checked"):
            scene_regen_queue.enqueue_cast_check(task_id)

    def test_it_says_how_much_there_is_to_look_at(self, task_root):
        task_id = a_video(task_root)
        scene_editor.update_scene(task_id, 2, keyword="a tired woman at a counter")
        job = scene_regen_queue._Job(task_id=task_id, index=-1, keyword="",
                                     image_style=None, anchor="",
                                     kind=scene_regen_queue.CAST_CHECK)
        answer = [[], [], [("M1", "a tired woman")]] + [[]] * 7
        with patch.object(llm, "check_cast", return_value=answer):
            scene_regen_queue._run_cast(job)
        assert (job.state, job.prompt) == ("done", "1 to look at, in 1 scene")

    def test_the_routes(self, task_root, client):
        task_id = a_video(task_root)
        scene_editor.update_scene(task_id, 1, keyword=f"{MARIA} at the door")
        named = client.post(f"/api/v1/tasks/{task_id}/cast/name")
        assert named.status_code == 200, named.text
        assert named.json()["data"] == {"scenes": 1}
        queued = client.post(f"/api/v1/tasks/{task_id}/cast/check")
        assert queued.status_code == 200, queued.text
        assert queued.json()["data"]["kind"] == "cast_check"
        scene_editor.update_scene(task_id, 2, keyword="a tired woman at a counter")
        answer = [[], [], [("M1", "a tired woman")]] + [[]] * 7
        with patch.object(llm, "check_cast", return_value=answer):
            found = cast.check(task_id)["proposals"]
        accepted = client.post(
            f"/api/v1/tasks/{task_id}/cast/proposals/accept",
            json={"proposals": [{"scene": found[0]["scene"], "member": "maria"}]})
        assert accepted.status_code == 200, accepted.text
        assert accepted.json()["data"]["accepted"] == 1
        assert prompts(task_id)[2] == "@maria at a counter"
        dismissed = client.post(f"/api/v1/tasks/{task_id}/cast/proposals/dismiss", json={})
        assert dismissed.status_code == 200, dismissed.text


class TestAScenePlanNamesItsCastInItsPrompts:
    PLAN = {
        "subject": "Clocks",
        "cast": [
            {"id": "maria", "kind": "character", "name": "Maria", "look": MARIA},
            {"id": "shop", "kind": "place", "name": "the clock shop", "look": SHOP},
        ],
        "scenes": [
            {"narration": "Maria opened the shop.",
             "prompt": "@maria unlocking the door of @shop at dawn"},
            {"narration": "Nobody came.", "prompt": "an empty street"},
            {"narration": "She waited.", "prompt": "@maria at the counter",
             "cast": ["shop"]},
        ],
    }

    def parsed(self, **changes):
        plan = json.loads(json.dumps(self.PLAN))
        plan.update(changes)
        return scene_plan.parse(json.dumps(plan))

    def test_whoever_a_prompt_names_is_in_its_picture(self):
        plan = self.parsed()
        assert [scene["cast"] for scene in plan["scenes"]] == [
            ["maria", "shop"], [], ["shop", "maria"]]
        assert plan["scenes"][0]["prompt"] == "@maria unlocking the door of @shop at dawn"

    def test_a_name_that_names_nobody_is_refused(self):
        scenes = json.loads(json.dumps(self.PLAN["scenes"]))
        scenes[1]["prompt"] = "@mria in an empty street"
        with pytest.raises(scene_plan.ScenePlanError,
                           match="scene 2's prompt names @mria"):
            self.parsed(scenes=scenes)

    def test_a_photo_scene_may_name_somebody_and_is_drawn_from_the_photo(self):
        scenes = json.loads(json.dumps(self.PLAN["scenes"]))
        scenes[0].update(image="photo", photo_name="Maria Lopez")
        assert self.parsed(scenes=scenes)["scenes"][0]["cast"] == []

    def test_a_plan_without_a_cast_keeps_its_at_signs(self):
        plan = scene_plan.parse(json.dumps({
            "subject": "x",
            "scenes": [{"narration": "One.", "prompt": "a sign reading @home"}]}))
        assert plan["scenes"][0]["cast"] == []

    def test_the_scenes_are_checked_against_the_plan_s_cast_when_they_are_cut(
            self, task_root):
        from test.services.test_prompt_review_before_drawing import _run_to_the_checkpoint

        _run_to_the_checkpoint(task_root, "planned")
        plan = self.parsed()
        planned = scene_plan.stored(plan) + [{"narration": "", "photo": None}] * 7

        class Params:
            cast_plan = plan["cast"]
            scene_plan = planned
            consistent_cast = True

        scene_editor.update_scene("planned", 1, keyword="the little clock shop, empty")
        answer = [[], [("M2", "the little clock shop")]] + [[]] * 8
        with patch.object(llm, "check_cast", return_value=answer) as asked:
            cast.after_scenes("planned", Params)
        assert asked.called
        assert [(one["index"], one["member"]) for one in cast.proposals("planned")] == [
            (1, "shop")]


class TestThePage:
    from pathlib import Path as _Path

    PAGE = _Path(__file__).resolve().parents[2] / "resource/public/editor"
    JS = (PAGE / "editor.js").read_text(encoding="utf-8").replace("\r\n", "\n")
    CAST_JS = (PAGE / "editor-cast.js").read_text(encoding="utf-8").replace("\r\n", "\n")

    def body(self, source, name):
        for opener in (f"\nasync function {name}(", f"\nfunction {name}("):
            if opener in source:
                return source.split(opener)[1].split("\n}\n")[0]
        raise AssertionError(name)

    def test_the_scene_panel_reads_the_prompt_being_typed(self):
        assert "castBox(scene, keyword.input)" in self.body(self.JS, "drawInspector")
        body = self.body(self.CAST_JS, "castBox")
        assert 'prompt.addEventListener("input", fill);' in body
        assert "castMentions(prompt);" in body

    def test_a_prompt_saved_with_a_new_name_shows_who_is_in_the_picture(self):
        body = self.body(self.JS, "savePromptEdit")
        assert "now.cast = kept.cast || [];" in body
        assert "box.castRedraw()" in body

    def test_typing_an_at_sign_offers_the_cast(self):
        body = self.body(self.CAST_JS, "castMentions")
        assert "member.id.startsWith(word)" in body
        # mousedown: a click would take the cursor out of the prompt first.
        assert 'row.addEventListener("mousedown"' in body

    def test_the_check_s_job_is_not_called_a_deleted_scene(self):
        body = self.body(self.JS, "drawQueue")
        assert 'job.kind === "cast_check" ? "The cast in the scenes"' in body

    def test_what_the_check_found_can_be_added_one_by_one_or_all(self):
        body = self.body(self.CAST_JS, "castProposals")
        assert 'castSettle("accept", [one])' in body
        assert 'castSettle("accept"))' in body and 'castSettle("dismiss"))' in body


class TestGlasses:
    """Named for everybody, glasses were drawn on a man who has none once the
    prompt only named him. They are named for those who wear them."""

    def kept(self, description):
        return material._with_references_prompt("Maria at the door", [
            {"name": "Maria", "kind": "character", "description": description,
             "b64": "AAAA"}])

    def test_they_are_not_named_for_somebody_who_has_none(self):
        assert "glasses" not in self.kept("a woman in her thirties, green raincoat")

    def test_they_are_named_for_somebody_who_wears_them(self, task_root):
        assert "the same face, hair, glasses or other accessories" in self.kept(
            "a woman in her thirties, round glasses, green raincoat")
        task_id = a_video(task_root)
        approve_everyone(task_id)
        scene = scene_manifest.load(task_id)["scenes"][1]
        assert cast.references_for(task_id, scene)[0]["description"].startswith("a woman")
