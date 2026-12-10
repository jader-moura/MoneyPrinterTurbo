"""Narration lines recorded again several at once, and by another narrator.

Pinned here:

* a line can be said by another voice than the video's own, and the video's
  own voice is not changed by it;
* several lines, or all of them, are queued in one request, each as its own
  job, in order, with the narrator that was chosen;
* asking again for lines already waiting is not an error;
* the page: lines are chosen on the Voice track like scenes, "all" means all
  the lines while a line is selected, and the panel offers the narrator.
"""

from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app import asgi
from app.services import narration_retake, scene_editor, scene_regen_queue
from app.services import state as sm

from test.services.test_narration_pauses import LINES, _loud, task_root  # noqa: F401
from test.services.test_narration_retake import (  # noqa: F401 - fixtures
    _job,
    _recorder,
    _work_one,
    video,
)

PAGE = Path(__file__).resolve().parents[2] / "resource/public/editor"
VOICE = (PAGE / "editor-voice.js").read_text(encoding="utf-8").replace("\r\n", "\n")
SELECT = (PAGE / "editor-select.js").read_text(encoding="utf-8").replace("\r\n", "\n")
EDITOR = (PAGE / "editor.js").read_text(encoding="utf-8").replace("\r\n", "\n")
HTML = (PAGE / "index.html").read_text(encoding="utf-8").replace("\r\n", "\n")


def _function(name, source=VOICE):
    return source.split(f"function {name}(")[1].split("\n}\n")[0]


@pytest.fixture
def narrated(video, monkeypatch):  # noqa: F811
    """The video, a queue worked by hand, and a voice that remembers which
    narrator said each line."""
    root, task_id = video
    scene_regen_queue._reset_for_tests()
    said = []

    def record_with(params, voice_name=""):
        own = _recorder(1.0)

        def record(text, target):
            said.append((voice_name or params.voice_name, text))
            return own(text, target)
        return record

    monkeypatch.setattr(scene_regen_queue, "_ensure_worker", lambda: None)
    monkeypatch.setattr(narration_retake, "_record", record_with)
    monkeypatch.setattr(
        scene_editor, "load_params",
        lambda task: type("Params", (), {
            "voice_name": "the-videos-voice", "voice_rate": 1.0,
            "video_language": "en"})())
    yield root, task_id, said
    scene_regen_queue._reset_for_tests()


class TestAnotherNarrator:
    def test_the_line_is_said_by_the_voice_that_was_chosen(self, narrated):
        root, task_id, said = narrated
        job = scene_regen_queue.enqueue_retake(task_id, 1, "another-voice")
        assert job["voice"] == "another-voice"

        _work_one()
        assert _job(task_id, job["id"])["state"] == "done"
        assert [who for who, _ in said] == ["another-voice"]
        # Still four lines of sound: the take went where the old one was.
        assert len(_loud(root / task_id / "audio.mp3")) == 4

    def test_without_one_it_is_the_videos_own_voice(self, narrated):
        _, task_id, said = narrated
        scene_regen_queue.enqueue_retake(task_id, 1)
        _work_one()
        assert [who for who, _ in said] == ["the-videos-voice"]

    def test_the_videos_own_voice_is_not_changed(self, narrated):
        _, task_id, _ = narrated
        scene_regen_queue.enqueue_retake(task_id, 1, "another-voice")
        _work_one()
        assert narration_retake.narrator(task_id)["voice"] == "the-videos-voice"

    def test_a_name_that_cannot_be_a_voice_is_refused(self, narrated):
        _, task_id, _ = narrated
        with pytest.raises(scene_editor.SceneError, match="not the name of a voice"):
            scene_regen_queue.enqueue_retake(task_id, 1, "x" * 301)


class TestSeveralLines:
    def test_the_lines_named_are_queued_in_their_order(self, narrated):
        _, task_id, said = narrated
        made = scene_regen_queue.enqueue_retakes(task_id, [2, 0], "another-voice")
        assert made == {"queued": [0, 2], "waiting": []}

        _work_one()
        _work_one()
        assert [who for who, _ in said] == ["another-voice", "another-voice"]
        assert not scene_regen_queue.snapshot()["busy"]

    def test_with_none_named_it_is_every_line(self, narrated):
        _, task_id, _ = narrated
        made = scene_regen_queue.enqueue_retakes(task_id)
        assert made["queued"] == list(range(len(LINES)))

    def test_asking_again_for_lines_already_waiting_is_not_an_error(self, narrated):
        _, task_id, _ = narrated
        scene_regen_queue.enqueue_retakes(task_id, [1])
        made = scene_regen_queue.enqueue_retakes(task_id, [0, 1, 2])
        assert made == {"queued": [0, 2], "waiting": [1]}

    def test_a_line_that_is_not_there_queues_nothing(self, narrated):
        _, task_id, _ = narrated
        with pytest.raises(scene_editor.SceneError, match="no narration line 9"):
            scene_regen_queue.enqueue_retakes(task_id, [0, 8])
        assert not scene_regen_queue.snapshot()["busy"]

    def test_over_http(self, narrated):
        _, task_id, _ = narrated
        sm.state.update_task(task_id, state=1)
        client = TestClient(asgi.app)

        told = client.get(f"/api/v1/tasks/{task_id}/narration/voice").json()["data"]
        assert told["voice"] == "the-videos-voice" and told["language"] == "en"
        assert {"id": "chatterbox", "label": "Chatterbox (local)"} in told["servers"]

        made = client.post(
            f"/api/v1/tasks/{task_id}/narration/retake",
            json={"lines": [0, 1], "voice": "another-voice"})
        assert made.status_code == 200, made.text
        assert made.json()["data"]["queued"] == [0, 1]
        every = client.post(f"/api/v1/tasks/{task_id}/narration/retake", json={})
        assert every.json()["data"] == {"queued": [2, 3], "waiting": [0, 1]}
        # One line is still read by its number, not taken for "voice".
        one = client.get(f"/api/v1/tasks/{task_id}/narration/1")
        assert one.status_code == 200 and one.json()["data"]["index"] == 1


class TestThePage:
    def test_its_file_is_loaded_before_the_editor(self):
        assert HTML.index('src="editor-voice.js"') < HTML.index('src="editor.js"')

    def test_ctrl_and_shift_choose_lines_on_the_voice_track(self):
        drawn = EDITOR.split("function drawVoice(")[1].split("\n}\n")[0]
        assert "if (pickLine(event, index)) return;" in drawn
        pick = _function("pickLine")
        assert "event.ctrlKey || event.metaKey" in pick and "event.shiftKey" in pick
        assert "markPickedLines();" in EDITOR.split("function markLine(")[1].split("\n}\n")[0]

    def test_all_means_all_the_lines_while_a_line_is_selected(self):
        every = SELECT.split("function selectAllScenes(")[1].split("\n}\n")[0]
        assert "if (state.line >= 0 && selectAllLines()) return;" in every
        assert "selectAllLines" in _function("drawLineChoosing")

    def test_several_lines_have_a_panel_of_their_own(self):
        panel = EDITOR.split("function drawLinePanel(")[1].split("\n}\n")[0]
        assert "if (drawLinesPanel()) return;" in panel
        # One line: its words and its narrator in one part of the panel.
        assert "drawNarratorFields(again);" in panel
        assert "retakeLine(line, newWords(), narratorPick.voice)" in panel
        assert "drawNarratorGroup(" not in panel
        several = _function("drawLinesPanel")
        assert "if (lines.length < 2) return false;" in several
        assert "drawNarratorGroup(lines" in several

    def test_the_narrator_is_chosen_from_the_voices_of_a_service(self):
        loaded = _function("loadNarrator")
        assert "/narration/voice" in loaded
        assert "/new-video/voices?" in _function("loadNarratorVoices")
        fields = _function("drawNarratorFields")
        assert "optgroup" in fields and "This video's voice" in fields
        assert "drawNarratorFields(box);" in _function("drawNarratorGroup")

    def test_the_voices_appear_once_read_even_after_the_panel_was_redrawn(self):
        # The panel that asked for them is usually gone by then: the list stayed
        # at "Choose a voice…" with nothing under it.
        assert "loadNarrator(redrawNarrator);" in _function("drawNarratorFields")
        assert 'querySelector(".narrator-fields")' in _function("redrawNarrator")
        assert "box.isConnected" not in VOICE

    def test_the_voice_can_be_heard_before_anything_is_recorded(self):
        heard = _function("hearNarrator")
        assert "/new-video/voice-preview" in heard
        assert "voice_name: narratorPick.voice" in heard

    def test_one_request_sends_all_the_chosen_lines(self):
        sent = _function("retakeLines")
        assert "/narration/retake" in sent and '{ lines, voice: voice || "" }' in sent

    def test_the_video_voice_or_another_is_a_choice_for_one_line_or_several(self):
        group = _function("drawNarratorGroup")
        assert "record.disabled = !!refusal || !!state.busy;" in group
        sent = EDITOR.split("async function retakeLine(")[1].split("\n}\n")[0]
        assert "text || voice ? { text, voice } : undefined" in sent
