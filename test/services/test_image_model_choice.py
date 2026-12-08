"""The image server's model is chosen per video, and per redraw.

Why this file exists
--------------------
Every picture was drawn by config.toml's ``openai_image_model``, so trying
Z-Image Turbo on one video meant changing it for all of them. A video now
pins the model it is made with (like its style), the new-video form can pick
it, and a redraw or an added scene can pick another for that picture alone.
"""

from unittest.mock import patch

import pytest

from app.config import config
from app.models.schema import VideoParams
from app.services import material, scene_editor, scene_manifest, task
from app.services import task_artifacts
from app.services import state as sm
from app.utils import utils


@pytest.fixture
def task_root(tmp_path, monkeypatch):
    root = tmp_path / "tasks"

    def fake_task_dir(sub_dir: str = ""):
        target = root / sub_dir if sub_dir else root
        target.mkdir(parents=True, exist_ok=True)
        return str(target)

    monkeypatch.setattr(utils, "task_dir", fake_task_dir)
    return root


@pytest.fixture(autouse=True)
def settings_say_qwen(monkeypatch):
    monkeypatch.setitem(config.app, "openai_image_base_url", "http://127.0.0.1:1/v1")
    monkeypatch.setitem(config.app, "openai_image_model", "qwen-image-edit-2511")
    # Google's only where a test gives a key (config.toml may have one).
    monkeypatch.setitem(config.app, "google_image_api_key", "")
    # Never the real image server.
    monkeypatch.setattr(material, "_MODELS_SEEN", [0.0, "", []])


@pytest.fixture(autouse=True)
def idle_task():
    with patch.object(sm.state, "get_task", return_value=None):
        yield


def _reviewed_task(task_root, task_id, *, model=""):
    params = VideoParams(video_subject="seeds", video_script="One. Two.",
                         video_source="openai_image", video_clip_duration=5,
                         image_model=model)
    task_artifacts.write_script_data(task_id, {
        "script": "One. Two.", "search_terms": ["a", "b"],
        "params": params.model_dump()})
    directory = task_root / task_id
    directory.mkdir(parents=True, exist_ok=True)
    materials = []
    for index in range(2):
        target = directory / f"{index + 1}.png"
        target.write_bytes(b"x")
        materials.append(str(target))
    audio = directory / "audio.mp3"
    audio.write_bytes(b"x")
    scene_manifest.record_prepared_artifacts(
        task_id, video_script="One. Two.", video_terms=["a", "b"],
        materials=materials, audio_file=str(audio), audio_duration=8.0,
        subtitle_path="", video_source="openai_image", clip_duration=5)
    return task_id


def _drawn_by(task_root, task_id, call, **kwargs):
    """The model the picture's request would name, and the scene."""
    replacement = task_root / task_id / f"new-{len(kwargs)}.png"
    replacement.write_bytes(b"y")
    seen = {}

    def fake_download_videos(**_call_kwargs):
        seen["model"] = material._openai_image_endpoint()[1]
        return [str(replacement)]

    with patch.object(material, "download_videos", side_effect=fake_download_videos):
        scene = call(task_id, **kwargs)
    return seen["model"], scene


def _redraw(task_id, **kwargs):
    return scene_editor.regenerate_material(task_id, 0, **kwargs)


def _add(task_id, **kwargs):
    return scene_editor.add_scene(task_id, keyword="a jar of coins", **kwargs)


class TestTheModelInForce:
    def test_config_says_which_unless_something_was_chosen(self):
        assert material._openai_image_endpoint()[1] == "qwen-image-edit-2511"
        with material.drawing_with("zimage-turbo"):
            assert material._openai_image_endpoint()[1] == "zimage-turbo"
            with material.drawing_with(""):
                assert material._openai_image_endpoint()[1] == "zimage-turbo"
        assert material._openai_image_endpoint()[1] == "qwen-image-edit-2511"

    def test_the_server_offers_its_models_with_config_first(self):
        class Answer:
            def json(self):
                return {"models": ["zimage-turbo"], "alsoDraws": ["qwen-image-edit-2511"]}

        with patch.object(material.requests, "get", return_value=Answer()) as asked:
            assert material.image_models() == ["qwen-image-edit-2511", "zimage-turbo"]
            # Kept a while: the editor asks each time it opens a video.
            material.image_models()
        assert asked.call_count == 1
        assert material.image_model_options()[1] == {
            "id": "zimage-turbo", "label": "Z-Image Turbo"}

    def test_a_server_that_does_not_answer_offers_what_config_says(self):
        with patch.object(material.requests, "get", side_effect=OSError("down")):
            assert material.image_models() == ["qwen-image-edit-2511"]


class TestAVideoKeepsItsModel:
    def test_config_s_model_is_pinned_when_none_was_chosen(self):
        params = VideoParams(video_subject="x", video_source="openai_image")
        task.pin_image_model(params)
        assert params.image_model == "qwen-image-edit-2511"

    def test_a_chosen_model_is_not_overwritten(self):
        params = VideoParams(video_subject="x", video_source="openai_image",
                             image_model="zimage-turbo")
        task.pin_image_model(params)
        assert params.image_model == "zimage-turbo"

    def test_stock_footage_has_no_model(self):
        params = VideoParams(video_subject="x", video_source="pexels")
        task.pin_image_model(params)
        assert params.image_model == ""


class TestARedrawPicksItsOwn:
    def test_by_default_the_video_s_model_draws_it(self, task_root):
        task_id = _reviewed_task(task_root, "default", model="zimage-turbo")
        model, _ = _drawn_by(task_root, task_id, _redraw)
        assert model == "zimage-turbo"

    def test_a_video_from_before_draws_with_config_s(self, task_root):
        task_id = _reviewed_task(task_root, "older")
        model, _ = _drawn_by(task_root, task_id, _redraw)
        assert model == "qwen-image-edit-2511"

    def test_a_chosen_model_draws_it_and_is_remembered(self, task_root):
        task_id = _reviewed_task(task_root, "chosen", model="qwen-image-edit-2511")
        model, scene = _drawn_by(task_root, task_id, _redraw, image_model="zimage-turbo")
        assert model == "zimage-turbo"
        assert scene_manifest.load(task_id)["scenes"][0]["image_model"] == "zimage-turbo"
        # Drawn again without saying: the scene's own choice.
        model, _ = _drawn_by(task_root, task_id, _redraw, keyword="again")
        assert model == "zimage-turbo"
        # "" goes back to the video's, and forgets the scene's.
        model, _ = _drawn_by(task_root, task_id, _redraw, image_model="")
        assert model == "qwen-image-edit-2511"
        assert "image_model" not in scene_manifest.load(task_id)["scenes"][0]

    def test_an_added_scene_can_pick_one(self, task_root):
        task_id = _reviewed_task(task_root, "added", model="qwen-image-edit-2511")
        model, scene = _drawn_by(task_root, task_id, _add, image_model="zimage-turbo")
        assert model == "zimage-turbo"
        assert scene["image_model"] == "zimage-turbo"

    def test_the_editor_is_told_the_models_and_the_video_s(self, task_root):
        task_id = _reviewed_task(task_root, "described", model="zimage-turbo")
        with patch.object(material, "image_models",
                          return_value=["qwen-image-edit-2511", "zimage-turbo"]):
            payload = scene_editor.describe(task_id)
        assert payload["image_model"] == "zimage-turbo"
        assert [one["id"] for one in payload["image_models"]] == [
            "qwen-image-edit-2511", "zimage-turbo"]


class TestTheRestIsDrawnWithAnother:
    """Google's credit ran out halfway: what is missing is drawn with
    another model, and the video keeps that one."""

    MODELS = ["qwen-image-edit-2511", "zimage-turbo", "google:gemini-3-pro-image"]

    def test_the_video_changes_model(self, task_root):
        task_id = _reviewed_task(task_root, "switched", model="google:gemini-3-pro-image")
        with patch.object(material, "image_models", return_value=self.MODELS):
            scene_editor.set_video_image_model(task_id, "zimage-turbo")
        assert scene_editor.load_params(task_id).image_model == "zimage-turbo"
        # A redraw that picks nothing is drawn with it.
        model, _ = _drawn_by(task_root, task_id, _redraw)
        assert model == "zimage-turbo"

    def test_a_model_not_offered_is_refused(self, task_root):
        task_id = _reviewed_task(task_root, "refused", model="zimage-turbo")
        with patch.object(material, "image_models", return_value=self.MODELS):
            with pytest.raises(scene_manifest.SceneError, match="not a picture model"):
                scene_editor.set_video_image_model(task_id, "dall-e-9")
        assert scene_editor.load_params(task_id).image_model == "zimage-turbo"

    def test_drawing_what_is_missing_sets_it_first(self):
        from app.services import cast, scene_regen_queue

        order = []
        with patch.object(scene_regen_queue.scene_manifest, "load",
                          return_value={"scenes": [{"index": 0, "material": ""}]}), \
             patch.object(scene_editor, "set_video_image_model",
                          side_effect=lambda *a: order.append(("model", a))), \
             patch.object(cast, "require_approved",
                          side_effect=RuntimeError("stop here")):
            with pytest.raises(RuntimeError):
                scene_regen_queue.enqueue_pending("t", image_model="zimage-turbo")
            assert order == [("model", ("t", "zimage-turbo"))]
            order.clear()
            with pytest.raises(RuntimeError):
                scene_regen_queue.enqueue_pending("t")
            assert order == []


class TestGoogleDrawsIt:
    """A ``google:`` model is drawn by Google's Gemini API, not the server."""

    @pytest.fixture
    def google(self, monkeypatch):
        monkeypatch.setitem(config.app, "google_image_api_key", "test-key")
        monkeypatch.setitem(config.app, "google_image_models", [])
        sent = {}

        class Part:
            def __init__(self, data):
                self.inline_data = type("Inline", (), {"data": data})()

        class Models:
            def generate_content(self, *, model, contents, config):
                sent.update(model=model, contents=contents, config=config)
                content = type("Content", (), {"parts": [Part(b"\x89PNG-made")]})()
                return type("Answer", (), {
                    "candidates": [type("Candidate", (), {"content": content})()]})()

        class Client:
            def __init__(self, api_key):
                sent["key"] = api_key
                self.models = Models()

            def __enter__(self):
                return self

            def __exit__(self, *_exc):
                return False

        from google import genai
        monkeypatch.setattr(genai, "Client", Client)
        return sent

    def test_it_is_offered_only_with_a_key(self, monkeypatch, google):
        assert "google:gemini-nano-banana-2.1" in material.google_image_models()
        monkeypatch.setitem(config.app, "google_image_api_key", "")
        assert material.google_image_models() == []

    def test_the_picture_comes_from_google_and_not_the_server(self, google):
        with patch.object(material.requests, "post") as server:
            made, why = material._request_openai_image("http://x/v1/images", {
                "model": "google:gemini-3-pro-image", "prompt": "a barley field",
                "size": "1536x864", "n": 1})
        assert (made, why) == (b"\x89PNG-made", "")
        server.assert_not_called()
        assert google["model"] == "gemini-3-pro-image"
        assert google["key"] == "test-key"
        assert google["contents"][-1] == "a barley field"
        assert google["config"].image_config.aspect_ratio == "16:9"
        assert google["config"].image_config.image_size == "1K"

    def test_the_resolution_is_1k_unless_config_says(self, google, monkeypatch):
        payload = {"model": "google:gemini-3-pro-image", "prompt": "p",
                   "size": "1024x1024"}
        monkeypatch.setitem(config.app, "google_image_size", "4k")
        material._request_openai_image("http://x", payload)
        assert google["config"].image_config.image_size == "4K"
        monkeypatch.setitem(config.app, "google_image_size", "8K")
        material._request_openai_image("http://x", payload)
        assert google["config"].image_config.image_size == "1K"

    def test_the_cast_s_pictures_go_first(self, google):
        import base64

        png = base64.b64encode(b"\x89PNG\r\n\x1a\nxxxx").decode()
        material._request_openai_image("http://x", {
            "model": "google:gemini-nano-banana-2.1", "prompt": "Picture 1 is Rute.",
            "size": "1024x1536", "references": [png]})
        first, prompt = google["contents"]
        assert first.inline_data.mime_type == "image/png"
        assert prompt == "Picture 1 is Rute."
        assert google["config"].image_config.aspect_ratio == "2:3"

    def test_a_refusal_is_said(self, google, monkeypatch):
        from google.genai import errors

        def refuse(**_kwargs):
            raise errors.ClientError(400, {"error": {"message": "bad prompt"}})

        monkeypatch.setattr(material, "OPENAI_IMAGE_RETRY_BACKOFF_SECONDS", (0,))
        from google import genai
        client = genai.Client("k")
        client.models.generate_content = refuse
        monkeypatch.setattr(genai, "Client", lambda api_key: client)
        made, why = material._request_openai_image("http://x", {
            "model": "google:gemini-3-pro-image", "prompt": "p", "size": "1024x1024"})
        assert made is None and "400" in why

