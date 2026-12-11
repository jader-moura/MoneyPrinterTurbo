"""The user's own YouTube channels: what is kept, what is sent to YouTube.

Why these tests exist
---------------------
Nothing here may reach Google: every test replaces ``requests``. What they
pin down is what is easy to get wrong without noticing until a real channel
shows it:

* the tokens of a channel never leave the server in what the panel is given;
* a time to publish at makes the video private until then, and a time that
  has passed is refused rather than published at once;
* correcting a video sends back the category and the settings it has -
  ``videos.update`` erases what is left out;
* an upload goes on from where YouTube says it got to, not from the start.
"""

import json
import os
import time

import pytest

from app.services import youtube_channel as yt


class Answer:
    def __init__(self, status=200, payload=None, headers=None):
        self.status_code = status
        self._payload = payload if payload is not None else {}
        self.headers = headers or {}
        self.content = b"x"

    def json(self):
        return self._payload


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setattr(yt, "_dir", lambda: str(tmp_path))
    monkeypatch.setattr(yt.config, "app", {})
    with open(tmp_path / "client_secret.json", "w", encoding="utf-8") as handle:
        json.dump({"installed": {"client_id": "id", "client_secret": "s"}}, handle)
    yt._store(
        {
            "UC1": {
                "id": "UC1",
                "title": "First",
                "uploads": "UU1",
                "refresh_token": "refresh-secret",
                "access_token": "access-secret",
                "expires_at": time.time() + 3600,
            }
        }
    )
    return tmp_path


def test_channels_are_listed_without_their_tokens(home):
    text = json.dumps(yt.describe())
    assert "First" in text
    assert "refresh-secret" not in text and "access-secret" not in text


def test_without_the_client_file_the_panel_is_told_so(home):
    os.remove(home / "client_secret.json")
    answer = yt.describe()
    assert answer["ready"] is False
    assert "client_secret.json" in answer["setup_note"]
    assert answer["channels"] == []


def test_a_time_to_publish_at_makes_the_video_private_until_then(home):
    status = yt._visibility("public", "2099-01-02T03:04:05+00:00")
    assert status == {
        "privacyStatus": "private",
        "publishAt": "2099-01-02T03:04:05.000Z",
    }


def test_a_time_that_has_passed_is_refused(home):
    with pytest.raises(yt.YouTubeError, match="already passed"):
        yt._visibility("private", "2001-01-01T00:00:00+00:00")


def test_an_unknown_visibility_is_refused(home):
    with pytest.raises(yt.YouTubeError, match="visibility"):
        yt._visibility("everyone", None)


def test_a_token_that_ran_out_is_renewed_and_kept(home, monkeypatch):
    saved = yt._load()
    saved["UC1"]["expires_at"] = time.time() - 10
    yt._store(saved)
    asked = {}

    def post(url, data=None, timeout=None):
        asked.update(data)
        return Answer(payload={"access_token": "new", "expires_in": 3600})

    monkeypatch.setattr(yt.requests, "post", post)
    assert yt._access_token("UC1") == "new"
    assert asked["grant_type"] == "refresh_token"
    assert asked["refresh_token"] == "refresh-secret"
    assert yt._load()["UC1"]["access_token"] == "new"


def test_a_sign_in_that_ran_out_says_to_connect_again(home, monkeypatch):
    saved = yt._load()
    saved["UC1"]["expires_at"] = 0
    yt._store(saved)
    monkeypatch.setattr(
        yt.requests,
        "post",
        lambda *a, **k: Answer(400, {"error": "invalid_grant"}),
    )
    with pytest.raises(yt.YouTubeError, match="Connect the channel again"):
        yt._access_token("UC1")


def test_correcting_a_video_keeps_what_it_is_not_given(home, monkeypatch):
    sent = {}
    current = {
        "id": "v1",
        "snippet": {
            "title": "Old",
            "description": "Old words",
            "tags": ["a", "b"],
            "categoryId": "27",
            "defaultLanguage": "pt",
        },
        "status": {
            "privacyStatus": "private",
            "publishAt": "2099-01-01T00:00:00Z",
            "selfDeclaredMadeForKids": False,
            "uploadStatus": "processed",
        },
    }

    def request(method, url, params=None, json=None, headers=None, timeout=None):
        if method == "GET":
            return Answer(payload={"items": [current]})
        sent.update(json)
        return Answer(payload={"id": "v1", **json})

    monkeypatch.setattr(yt.requests, "request", request)
    row = yt.update_video("UC1", "v1", title="New")

    assert row["title"] == "New"
    assert sent["snippet"] == {
        "title": "New",
        "description": "Old words",
        "tags": ["a", "b"],
        "categoryId": "27",
        "defaultLanguage": "pt",
    }
    # Its time to publish at stays, and nothing read-only is sent back.
    assert sent["status"] == {
        "privacyStatus": "private",
        "publishAt": "2099-01-01T00:00:00Z",
        "selfDeclaredMadeForKids": False,
    }


def test_making_a_scheduled_video_public_drops_its_time(home, monkeypatch):
    sent = {}
    current = {
        "id": "v1",
        "snippet": {"title": "T", "categoryId": "22"},
        "status": {"privacyStatus": "private", "publishAt": "2099-01-01T00:00:00Z"},
    }

    def request(method, url, params=None, json=None, headers=None, timeout=None):
        if method == "GET":
            return Answer(payload={"items": [current]})
        sent.update(json)
        return Answer(payload={"id": "v1", **json})

    monkeypatch.setattr(yt.requests, "request", request)
    yt.update_video("UC1", "v1", privacy="public")
    assert sent["status"] == {"privacyStatus": "public"}


def test_a_title_youtube_would_refuse_is_refused_here(home):
    with pytest.raises(yt.YouTubeError, match="needs a title"):
        yt._text("  ", "words")
    with pytest.raises(yt.YouTubeError, match="100"):
        yt._text("x" * 101, "")


def test_an_upload_goes_on_from_where_youtube_got_to(home, monkeypatch):
    monkeypatch.setattr(yt, "CHUNK", 4)
    monkeypatch.setattr(yt.time, "sleep", lambda seconds: None)
    path = home / "final-1.mp4"
    path.write_bytes(b"0123456789")
    ranges = []
    replies = iter(
        [
            Answer(308, headers={"Range": "bytes=0-3"}),
            Answer(503, {"error": {"message": "busy"}}),  # the piece is lost
            Answer(308, headers={"Range": "bytes=0-5"}),  # "where did you get to?"
            Answer(201, {"id": "vid", "status": {"privacyStatus": "private"}}),
        ]
    )

    def post(url, params=None, json=None, headers=None, timeout=None):
        assert headers["X-Upload-Content-Length"] == "10"
        return Answer(headers={"Location": "https://session"})

    def put(url, data=None, headers=None, timeout=None):
        ranges.append(headers["Content-Range"])
        return next(replies)

    monkeypatch.setattr(yt.requests, "post", post)
    monkeypatch.setattr(yt.requests, "put", put)

    video = yt._send_file("UC1", str(path), {"snippet": {}}, "task")
    assert video["id"] == "vid"
    assert ranges == [
        "bytes 0-3/10",
        "bytes 4-7/10",
        "bytes */10",
        "bytes 6-9/10",
    ]
    assert yt.upload_status("task")["sent"] == 10


def test_a_video_youtube_refuses_stops_the_upload(home, monkeypatch):
    path = home / "final-1.mp4"
    path.write_bytes(b"0123")
    monkeypatch.setattr(
        yt.requests,
        "post",
        lambda *a, **k: Answer(403, {"error": {"message": "quota <b>exceeded</b>"}}),
    )
    with pytest.raises(yt.YouTubeError, match="quota exceeded"):
        yt._send_file("UC1", str(path), {}, "task")


def test_a_big_thumbnail_is_sent_as_a_jpeg_under_the_limit(home, monkeypatch):
    from PIL import Image

    monkeypatch.setattr(yt, "MAX_THUMBNAIL_BYTES", 20_000)
    path = home / "thumb.png"
    Image.effect_noise((640, 360), 80).convert("RGB").save(path)
    assert os.path.getsize(path) > 20_000
    data, kind = yt._thumbnail_bytes(str(path))
    assert kind == "image/jpeg"
    assert data[:2] == b"\xff\xd8"
    assert len(data) <= 20_000


# ---------------------------------------------------------------------------
# the channel a video is for
# ---------------------------------------------------------------------------

from app.models.schema import VideoParams  # noqa: E402
from app.services import (  # noqa: E402
    new_video,
    publish_metadata,
    scene_manifest,
    task_artifacts,
)

from test.services.test_scene_editor import (  # noqa: E402,F401
    _reviewed_task,
    idle_task,
    task_root,
)


def _started_for(task_id, channel_id):
    params = dict(scene_manifest.load_raw(task_id)["params"])
    params["youtube_channel_id"] = channel_id
    assert task_artifacts.patch_script_data(task_id, params=params)


def test_a_video_is_for_the_channel_chosen_when_it_was_started(home, task_root):
    task_id, _ = _reviewed_task(task_root)
    _started_for(task_id, "UC1")

    assert publish_metadata.channel(task_id) == "UC1"
    assert yt.describe(task_id)["channel_id"] == "UC1"


def test_the_channel_chosen_in_the_panel_wins_and_none_can_be_chosen(home, task_root):
    task_id, _ = _reviewed_task(task_root)
    _started_for(task_id, "UC1")

    assert yt.choose_channel(task_id, "")["channel_id"] == ""
    assert publish_metadata.channel(task_id) == ""
    assert yt.choose_channel(task_id, "UC1")["channel_id"] == "UC1"


def test_a_channel_that_is_not_connected_cannot_be_chosen(home, task_root):
    task_id, _ = _reviewed_task(task_root)
    with pytest.raises(yt.YouTubeError, match="not connected"):
        yt.choose_channel(task_id, "UC-someone-else")
    with pytest.raises(new_video.NewVideoError, match="not connected"):
        new_video.build_params(
            {"video_subject": "cats", "youtube_channel_id": "UC-someone-else"}
        )


def test_a_channel_disconnected_since_is_no_choice_any_more(home, task_root):
    task_id, _ = _reviewed_task(task_root)
    yt.choose_channel(task_id, "UC1")
    yt._store({})
    assert yt.describe(task_id)["channel_id"] == ""


def test_a_new_video_keeps_its_channel_in_its_parameters(home):
    params = new_video.build_params(
        {"video_subject": "cats", "youtube_channel_id": "UC1"}
    )
    assert params.youtube_channel_id == "UC1"
    assert "youtube_channel_id" in VideoParams.model_fields


def test_sending_with_no_channel_chosen_says_so(home, task_root):
    task_id, _ = _reviewed_task(task_root)
    with pytest.raises(yt.YouTubeError, match="choose the channel"):
        yt.start_upload(task_id)


def test_a_sign_in_walked_away_from_can_be_stopped_and_started_again(home):
    first = yt.begin_signin()
    assert yt.signin_status()["status"] == "waiting"
    assert yt.cancel_signin() == {"status": "idle", "message": ""}
    second = yt.begin_signin()
    assert second["url"] != first["url"]
    assert yt.signin_status()["status"] == "waiting"
    yt.cancel_signin()
