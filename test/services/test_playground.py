"""The playground: a chat that draws pictures.

Why these tests exist
---------------------
The playground talks to the same image server a video does, and to Google's
paid models. So what is pinned is what is sent (a style wraps a description,
never an instruction to change a picture), that a paid model is never asked
without the charge being accepted, that one failed picture does not stop the
others, and that nothing of a request reaches a path but a checked id.

No test here reaches a real server: ``material._request_openai_image`` is
replaced, and pictures are drawn in the test's own thread.
"""

import base64
import io
import os

import pytest
from PIL import Image

from app.services import material
from app.services import playground as play


def _png(colour=(200, 30, 30), size=(64, 36)) -> bytes:
    buffer = io.BytesIO()
    Image.new("RGB", size, colour).save(buffer, format="PNG")
    return buffer.getvalue()


@pytest.fixture
def room(tmp_path, monkeypatch):
    """An empty playground whose pictures are drawn at once, by a stand-in."""
    monkeypatch.setattr(play, "_root", lambda: str(tmp_path))
    monkeypatch.setattr(
        material, "image_model_options",
        lambda models=None: [
            {"id": "local-a", "label": "Local A"},
            {"id": "local-b", "label": "Local B"},
            {"id": "google:gemini-x", "label": "Google X (paid)"},
        ],
    )
    monkeypatch.setattr(material, "configured_image_model", lambda: "local-a")
    monkeypatch.setattr(
        play, "image_server", lambda: {"url": "http://image.test", "running": True}
    )
    monkeypatch.setattr(
        material, "_openai_image_endpoint",
        lambda: ("http://image.test/v1/images/generations",
                 material._IMAGE_MODEL.get() or "local-a"),
    )
    monkeypatch.setattr(material, "_openai_image_size", lambda aspect: "1536x1024")
    sent = []

    def answer(endpoint, payload):
        sent.append(payload)
        if payload["model"] == "local-b" and "fail" in payload["prompt"]:
            return None, "the model ran out of memory"
        return _png(), ""

    monkeypatch.setattr(material, "_request_openai_image", answer)
    monkeypatch.setattr(play, "_enqueue", lambda job: play.draw(*job))
    return sent


def _last(chat):
    return chat["messages"][-1]


class TestDrawing:
    def test_a_message_is_drawn_once_per_model(self, room):
        chat = play.new_chat()
        play.send(chat["id"], "a lighthouse at dusk", models=["local-a", "local-b"])
        message = _last(play.chat(chat["id"]))
        assert [r["model"] for r in message["results"]] == ["local-a", "local-b"]
        assert [r["status"] for r in message["results"]] == ["done", "done"]
        assert [p["model"] for p in room] == ["local-a", "local-b"]
        for result in message["results"]:
            assert os.path.isfile(play.picture_file(chat["id"], result["picture"]))
            assert (result["width"], result["height"]) == (64, 36)

    def test_a_style_wraps_the_words_and_is_kept_with_the_picture(self, room):
        chat = play.new_chat()
        play.send(chat["id"], "a lighthouse", style="cinematic")
        result = _last(play.chat(chat["id"]))["results"][0]
        assert result["sent"].startswith("a lighthouse, cinematic film still")
        assert room[0]["prompt"] == result["sent"]
        assert room[0]["size"] == "1536x1024"
        assert "image" not in room[0]

    def test_without_a_style_the_words_go_as_they_are(self, room):
        chat = play.new_chat()
        play.send(chat["id"], "a lighthouse")
        assert room[0]["prompt"] == "a lighthouse"

    def test_an_own_style_must_say_where_the_words_go(self, room):
        chat = play.new_chat()
        with pytest.raises(play.PlaygroundError, match="{term}"):
            play.send(chat["id"], "a cat", template="watercolour")
        play.send(chat["id"], "a cat", template="{term}, watercolour")
        assert room[0]["prompt"] == "a cat, watercolour"

    def test_one_failed_picture_does_not_stop_the_other(self, room):
        chat = play.new_chat()
        play.send(chat["id"], "please fail", models=["local-b", "local-a"])
        first, second = _last(play.chat(chat["id"]))["results"]
        assert (first["status"], first["error"]) == ("failed", "the model ran out of memory")
        assert second["status"] == "done"

    def test_a_server_that_is_not_running_is_named(self, room, monkeypatch):
        import requests

        def refuse(endpoint, payload):
            try:
                raise requests.exceptions.ConnectionError("refused")
            except requests.exceptions.ConnectionError as exc:
                raise material.OpenAIImagePaidResultError("unconfirmed") from exc

        monkeypatch.setattr(material, "_request_openai_image", refuse)
        chat = play.new_chat()
        play.send(chat["id"], "a cat")
        result = _last(play.chat(chat["id"]))["results"][0]
        assert result["status"] == "failed"
        assert "is not answering" in result["error"]


class TestChangingAPicture:
    def test_a_follow_up_changes_the_picture_with_the_words_as_written(self, room):
        chat = play.new_chat()
        play.send(chat["id"], "a lighthouse", style="cinematic")
        first = _last(play.chat(chat["id"]))["results"][0]["picture"]
        play.send(chat["id"], "make it night", style="cinematic", from_picture=first)

        payload = room[-1]
        assert payload["prompt"] == "make it night"  # an instruction: no style
        assert payload["follow"] == "picture"
        assert Image.open(io.BytesIO(base64.b64decode(payload["image"]))).size == (64, 36)
        message = _last(play.chat(chat["id"]))
        assert message["from"] == first and message["style"] == ""

    def test_a_picture_of_the_users_own_is_kept_and_changed(self, room):
        chat = play.new_chat()
        upload = "data:image/png;base64," + base64.b64encode(_png((0, 0, 255))).decode()
        play.send(chat["id"], "turn it into clay", upload=upload)
        message = _last(play.chat(chat["id"]))
        assert message["uploaded"] is True
        assert os.path.isfile(play.picture_file(chat["id"], message["from"]))
        assert room[-1]["follow"] == "picture"

    def test_a_file_that_is_no_picture_is_refused(self, room):
        chat = play.new_chat()
        with pytest.raises(play.PlaygroundError, match="not a usable picture"):
            play.send(chat["id"], "x", upload=base64.b64encode(b"hello").decode())
        assert room == []

    def test_a_picture_of_another_chat_cannot_be_used(self, room):
        one, other = play.new_chat(), play.new_chat()
        play.send(one["id"], "a cat")
        picture = _last(play.chat(one["id"]))["results"][0]["picture"]
        with pytest.raises(play.PlaygroundError, match="does not exist"):
            play.send(other["id"], "make it blue", from_picture=picture)


class TestWhatIsRefused:
    def test_a_paid_model_needs_the_charge_accepted_every_time(self, room):
        chat = play.new_chat()
        with pytest.raises(play.PlaygroundError, match="charged per picture"):
            play.send(chat["id"], "a cat", models=["local-a", "google:gemini-x"])
        assert room == [] and play.chat(chat["id"])["messages"] == []
        play.send(chat["id"], "a cat", models=["google:gemini-x"], confirm_charge=True)
        assert room[0]["model"] == "google:gemini-x"

    def test_a_model_that_is_not_offered_is_refused(self, room):
        chat = play.new_chat()
        with pytest.raises(play.PlaygroundError, match="not a model"):
            play.send(chat["id"], "a cat", models=["someone-elses"])

    def test_empty_words_too_many_models_and_odd_formats_are_refused(self, room):
        chat = play.new_chat()
        with pytest.raises(play.PlaygroundError, match="write what"):
            play.send(chat["id"], "   ")
        with pytest.raises(play.PlaygroundError, match="format"):
            play.send(chat["id"], "a cat", aspect="21:9")
        with pytest.raises(play.PlaygroundError, match="presets"):
            play.send(chat["id"], "a cat", style="no-such-style")
        with pytest.raises(play.PlaygroundError, match="at most"):
            play.send(chat["id"], "a cat", models=["a", "b", "c", "d", "e"])

    @pytest.mark.parametrize("bad", ["", "..", "../x", "ABCDEFGH", "a" * 40])
    def test_an_id_cannot_reach_another_folder(self, room, bad):
        with pytest.raises(play.PlaygroundError):
            play.chat(bad)
        chat = play.new_chat()
        with pytest.raises(play.PlaygroundError):
            play.picture_file(chat["id"], bad or "x")
        with pytest.raises(play.PlaygroundError):
            play.picture_file(chat["id"], "../chat.json")


class TestChats:
    def test_chats_are_listed_newest_first_with_a_cover(self, room):
        first = play.new_chat()
        play.send(first["id"], "a lighthouse at dusk")
        listed = play.chats()
        assert listed[0]["title"] == "a lighthouse at dusk"
        assert listed[0]["pictures"] == 1 and listed[0]["cover"].endswith(".png")

    def test_a_chat_is_deleted_with_its_pictures(self, room, tmp_path):
        chat = play.new_chat()
        play.send(chat["id"], "a cat")
        play.delete_chat(chat["id"])
        assert play.chats() == []
        assert not os.path.exists(tmp_path / chat["id"])

    def test_a_picture_cut_off_by_a_restart_says_so(self, room, monkeypatch):
        monkeypatch.setattr(play, "_enqueue", lambda job: None)  # never drawn
        chat = play.new_chat()
        play.send(chat["id"], "a cat")
        assert _last(play.chat(chat["id"]))["results"][0]["status"] == "waiting"
        play._PENDING.clear()  # what a restart does
        result = _last(play.chat(chat["id"]))["results"][0]
        assert result["status"] == "failed" and "restarted" in result["error"]

    def test_the_page_is_offered_models_styles_and_formats(self, room):
        offer = play.options()
        assert [m["paid"] for m in offer["models"]] == [False, False, True]
        assert offer["default_model"] == "local-a"
        assert {"id": "16:9", "label": "Landscape 16:9"} in offer["aspects"]
        assert all("{term}" in style["template"] for style in offer["styles"])
