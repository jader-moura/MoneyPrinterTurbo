"""A video's narration is answered from memory, so the file is never held.

Answered the usual way it stays open for as long as the editor's player is
fetching it, and Windows refuses to replace an open file: recording one line
again failed with "[WinError 5] Access is denied".
"""

import os

import pytest
from fastapi import FastAPI
from fastapi.responses import FileResponse
from fastapi.testclient import TestClient

from app.asgi import TaskFiles, _asked_part

SOUND = bytes(range(256)) * 40


@pytest.fixture
def served(tmp_path):
    (tmp_path / "v").mkdir()
    (tmp_path / "v" / "audio.mp3").write_bytes(SOUND)
    (tmp_path / "v" / "final.mp4").write_bytes(b"picture")
    app = FastAPI()
    app.mount("/tasks", TaskFiles(directory=str(tmp_path)), name="")
    return TestClient(app), tmp_path / "v"


class TestThePartAskedFor:
    @pytest.mark.parametrize("asked, part", [
        ("bytes=0-9", (0, 9)), ("bytes=10-", (10, 99)), ("bytes=-5", (95, 99)),
        ("bytes=90-500", (90, 99)), ("bytes = 3 - 4", (3, 4)),
    ])
    def test_one_part_is_understood(self, asked, part):
        assert _asked_part(asked, 100) == part

    @pytest.mark.parametrize("asked", [
        "", "bytes=100-", "bytes=9-3", "bytes=-0", "bytes=-", "bytes=0-1,5-6", "lines=1-2"])
    def test_what_names_no_part_is_none(self, asked):
        assert _asked_part(asked, 100) is None


class TestTheNarrationIsAnsweredFromMemory:
    def test_whole(self, served):
        client, _ = served
        got = client.get("/tasks/v/audio.mp3")
        assert got.status_code == 200 and got.content == SOUND
        assert got.headers["accept-ranges"] == "bytes"
        assert got.headers["content-type"] == "audio/mpeg"
        assert got.headers["etag"]

    def test_a_part_so_the_player_can_seek(self, served):
        client, _ = served
        got = client.get("/tasks/v/audio.mp3", headers={"Range": "bytes=100-199"})
        assert got.status_code == 206 and got.content == SOUND[100:200]
        assert got.headers["content-range"] == f"bytes 100-199/{len(SOUND)}"

    def test_a_part_that_is_not_there(self, served):
        client, _ = served
        got = client.get("/tasks/v/audio.mp3", headers={"Range": f"bytes={len(SOUND)}-"})
        assert got.status_code == 416
        assert got.headers["content-range"] == f"bytes */{len(SOUND)}"

    def test_unchanged_is_still_said_without_sending_it(self, served):
        client, _ = served
        tag = client.get("/tasks/v/audio.mp3").headers["etag"]
        assert client.get("/tasks/v/audio.mp3",
                          headers={"If-None-Match": tag}).status_code == 304

    def test_the_file_is_closed_before_the_answer_is_sent(self, served):
        """The answer is made, nothing of it is sent yet, and the narration
        can already be replaced - what Windows refused."""
        _, folder = served
        path = folder / "audio.mp3"
        files = TaskFiles(directory=str(folder.parent))
        scope = {"type": "http", "method": "GET", "headers": []}
        answer = files.file_response(str(path), os.stat(path), scope)
        assert not isinstance(answer, FileResponse)
        fresh = folder / "audio.mp3.part.mp3"
        fresh.write_bytes(b"new take")
        os.replace(fresh, path)
        assert path.read_bytes() == b"new take"
        assert answer.body == SOUND

    def test_pictures_are_answered_as_before(self, served):
        client, folder = served
        files = TaskFiles(directory=str(folder.parent))
        path = folder / "final.mp4"
        scope = {"type": "http", "method": "GET", "headers": []}
        assert isinstance(files.file_response(str(path), os.stat(path), scope), FileResponse)
        assert client.get("/tasks/v/final.mp4").content == b"picture"
