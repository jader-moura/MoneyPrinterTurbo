"""A stretch of the recorded narration cut out between two points.

In the user's words: "we still don't have the ability of editing an audio in
the editor, we should be able of cutting the audio (capcut Ctrl + b) and
deleting a part of the audio selected".

What is pinned here:

* the sound between the two points is gone and an empty space as long is in
  its place: nothing after it moves, not the lines, not the captions, not the
  pictures ("it should have an empty space from the part it was removed");
* the captions and the words that were in it go with it;
* the words that went are out of the script and of the scene that says them;
* Ctrl+Z puts the recording back as it was, and redo takes the part out again;
* on the page, Ctrl+B cuts the voice when the voice is what is selected, and
  Delete takes the chosen part out.
"""

import json
from pathlib import Path

import pytest

from app.services import edit_history, finishing, narration_cut, scene_editor
from app.services import scene_manifest, scene_video, task_artifacts

from test.services.test_narration_pauses import (  # noqa: F401 - fixtures
    LINES,
    SRT,
    _lengths,
    _loud,
    _task,
    task_root,
)

ROOT = Path(__file__).resolve().parents[2]
PAGE = ROOT / "resource/public/editor"
JS = (PAGE / "editor.js").read_text(encoding="utf-8").replace("\r\n", "\n")
CUT = (PAGE / "editor-cut.js").read_text(encoding="utf-8").replace("\r\n", "\n")
NL = chr(10)
HTML = (PAGE / "index.html").read_text(encoding="utf-8").replace("\r\n", "\n")


@pytest.fixture
def video(task_root):  # noqa: F811
    return task_root, _task(task_root)


def _near(spans, wanted, by=0.11):
    assert len(spans) == len(wanted), spans
    for (start, end), (want_start, want_end) in zip(spans, wanted):
        assert abs(start - want_start) <= by and abs(end - want_end) <= by, (spans, wanted)


def _cues(root, task_id):
    return finishing.moviepy_subtitles(str(root / task_id / "subtitle.srt"))


class TestTheSound:
    def test_the_stretch_is_silent_and_nothing_after_it_moves(self, video):
        root, task_id = video
        made = narration_cut.cut(task_id, 6.0, 7.0)

        assert made["removed"] == 1.0 and made["duration"] == 13.0
        _near(_loud(root / task_id / "audio.mp3"),
              [(0.0, 2.0), (2.4, 4.0), (9.0, 12.0)])
        assert scene_manifest.load_raw(task_id)["audio_duration"] == 13

    def test_it_is_cut_where_it_was_asked_even_inside_a_line(self, video):
        root, task_id = video
        narration_cut.cut(task_id, 9.5, 11.0)
        _near(_loud(root / task_id / "audio.mp3"),
              [(0.0, 2.0), (2.4, 4.0), (6.0, 7.0), (9.0, 9.5), (11.0, 12.0)])

    def test_the_two_points_can_come_in_either_order(self, video):
        _, task_id = video
        assert narration_cut.cut(task_id, 7.0, 6.0)["removed"] == 1.0

    def test_the_start_of_the_voice_can_go_and_the_rest_stays_put(self, video):
        root, task_id = video
        narration_cut.cut(task_id, 0, 2.2)
        _near(_loud(root / task_id / "audio.mp3"),
              [(2.4, 4.0), (6.0, 7.0), (9.0, 12.0)])
        cues = _cues(root, task_id)
        assert [cue[1] for cue in cues] == [line.rstrip(".") for line in LINES[1:]]
        assert abs(cues[0][0][0] - 2.4) < 0.01


class TestWhatFollowsTheVoice:
    def test_a_silence_deleted_changes_no_caption(self, video):
        root, task_id = video
        narration_cut.cut(task_id, 4.5, 5.5)
        assert (root / task_id / "subtitle.srt").read_text("utf-8") == SRT
        assert all(line in scene_manifest.load_raw(task_id)["script"] for line in LINES)

    def test_a_line_inside_the_stretch_goes_and_the_others_keep_their_times(self, video):
        root, task_id = video
        before = _cues(root, task_id)
        made = narration_cut.cut(task_id, 5.5, 7.5)
        payload = scene_manifest.load_raw(task_id)

        assert (made["lines"], made["words"]) == (1, 4)
        assert _cues(root, task_id) == [before[0], before[1], before[3]]
        assert LINES[2] not in payload["script"]
        for line in (LINES[0], LINES[1], LINES[3]):
            assert line in payload["script"]
        assert [scene["narration"] for scene in payload["scenes"]] == [
            LINES[0], LINES[1], "", LINES[3]]
        assert not payload.get("audio_stale")

    def test_a_line_cut_through_loses_its_words_and_ends_at_the_cut(self, video):
        root, task_id = video
        before = _cues(root, task_id)
        made = narration_cut.cut(task_id, 1.0, 2.2)
        payload = scene_manifest.load_raw(task_id)
        cues = _cues(root, task_id)

        assert (made["lines"], made["words"]) == (0, 2)
        assert cues[0][1] == "The tent was"
        assert abs(cues[0][0][0]) < 0.01 and abs(cues[0][0][1] - 1.0) < 0.01
        assert cues[1:] == before[1:]
        assert "The tent was." in payload["script"]
        assert "still standing" not in payload["script"]
        assert payload["scenes"][0]["narration"] == "The tent was."

    def test_words_cut_from_the_start_and_the_middle_of_a_line(self):
        lines = ["The tent was still standing", "It was led by Igor Dyatlov"]
        script = "The tent was still standing.\nIt was led, by Igor Dyatlov."

        def without(index, first, last):
            span = narration_cut._part_span(script, lines, index, first, last)
            return narration_cut._without_part(script, *span)

        assert without(0, 0, 2) == "was still standing.\nIt was led, by Igor Dyatlov."
        assert without(1, 2, 3) == "The tent was still standing.\nIt was, by Igor Dyatlov."
        assert without(1, 4, 6) == "The tent was still standing.\nIt was led, by."
        assert without(0, 1, 3) == "The still standing.\nIt was led, by Igor Dyatlov."

    def test_the_word_times_lose_the_words_and_keep_the_rest_where_it_was(self, video):
        root, task_id = video
        words = root / task_id / finishing._SPOKEN_WORDS_FILE
        before = json.loads(words.read_text("utf-8"))["words"]
        narration_cut.cut(task_id, 5.5, 7.5)
        saved = json.loads(words.read_text("utf-8"))

        assert saved["audio"] == finishing._audio_stamp(str(root / task_id / "audio.mp3"))
        assert saved["words"] == before[:11] + before[15:]

    def test_the_pictures_stay_as_long_as_they_were(self, video):
        _, task_id = video
        before = _lengths(task_id)
        narration_cut.cut(task_id, 5.5, 7.5)
        narration_cut.cut(task_id, 2.2, 4.2)
        assert _lengths(task_id) == before


class TestUndo:
    def _state(self, root, task_id):
        directory = root / task_id
        payload = scene_manifest.load_raw(task_id)
        return {
            "loud": _loud(directory / "audio.mp3"),
            "srt": (directory / "subtitle.srt").read_text("utf-8"),
            "words": json.loads(
                (directory / finishing._SPOKEN_WORDS_FILE).read_text("utf-8"))["words"],
            "script": payload["script"],
            "length": payload["audio_duration"],
            "scenes": [(scene["narration"], scene["duration"])
                       for scene in payload["scenes"]],
            "stale": bool(payload.get("audio_stale")),
        }

    def test_undo_puts_the_recording_back_and_redo_cuts_it_again(self, video):
        root, task_id = video
        before = self._state(root, task_id)
        narration_cut.cut(task_id, 5.5, 7.5)
        cut = self._state(root, task_id)
        assert cut != before
        assert edit_history.state(task_id)["undo_label"] == "Cut narration"

        undone = scene_editor.undo(task_id)
        assert undone["narration"] is True and undone["label"] == "Cut narration"
        assert self._state(root, task_id) == before
        # The word times are still the ones of this recording: not heard again.
        assert finishing._saved_spoken_words(
            str(root / task_id / "audio.mp3"), str(root / task_id)) is not None

        assert scene_editor.redo(task_id)["narration"] is True
        assert self._state(root, task_id) == cut
        scene_editor.undo(task_id)
        assert self._state(root, task_id) == before

    def test_two_cuts_are_two_steps(self, video):
        root, task_id = video
        before = self._state(root, task_id)
        narration_cut.cut(task_id, 5.5, 7.5)
        middle = self._state(root, task_id)
        narration_cut.cut(task_id, 0.0, 2.2)

        scene_editor.undo(task_id)
        assert self._state(root, task_id) == middle
        scene_editor.undo(task_id)
        assert self._state(root, task_id) == before

    def test_a_recording_no_step_points_at_is_not_kept(self, video):
        root, task_id = video
        narration_cut.cut(task_id, 4.5, 5.5)
        kept = root / task_id / narration_cut.FOLDER
        assert len(list(kept.iterdir())) == 1

        edit_history.forget(task_id)
        narration_cut.prune(task_id)
        assert list(kept.iterdir()) == []

    def test_a_step_whose_recording_is_gone_says_so_and_stays(self, video):
        root, task_id = video
        narration_cut.cut(task_id, 4.5, 5.5)
        for folder in (root / task_id / narration_cut.FOLDER).iterdir():
            (folder / narration_cut._META).unlink()
        with pytest.raises(scene_editor.SceneError, match="no longer kept"):
            scene_editor.undo(task_id)
        assert edit_history.state(task_id)["undo"] == 1


class TestWhenItCannotBeDone:
    def _untouched(self, root, task_id, attempt, match):
        audio = (root / task_id / "audio.mp3").read_bytes()
        with pytest.raises(scene_editor.SceneError, match=match):
            attempt()
        assert (root / task_id / "audio.mp3").read_bytes() == audio
        assert (root / task_id / "subtitle.srt").read_text("utf-8") == SRT
        assert edit_history.state(task_id)["undo"] == 0

    def test_two_cuts_in_the_same_place(self, video):
        root, task_id = video
        self._untouched(root, task_id,
                        lambda: narration_cut.cut(task_id, 3.0, 3.01), "nothing between")

    def test_the_whole_narration(self, video):
        root, task_id = video
        self._untouched(root, task_id,
                        lambda: narration_cut.cut(task_id, 0, 13), "whole narration")

    def test_a_script_changed_since_the_recording(self, video):
        root, task_id = video
        task_artifacts.patch_script_data(task_id, audio_stale=True)
        self._untouched(root, task_id,
                        lambda: narration_cut.cut(task_id, 4.5, 5.5), "re-record")

    def test_not_while_video_scenes_are_made(self, video, monkeypatch):
        _, task_id = video

        def busy():
            raise scene_editor.SceneBusyError("video scenes are being made")

        monkeypatch.setattr(scene_video, "refuse_while_running", busy)
        with pytest.raises(scene_editor.SceneBusyError):
            narration_cut.cut(task_id, 4.5, 5.5)


class TestOverHttp:
    @pytest.fixture
    def client(self):
        from fastapi.testclient import TestClient

        from app import asgi

        return TestClient(asgi.app)

    def test_cut_and_undo(self, client, video):
        root, task_id = video
        base = f"/api/v1/tasks/{task_id}"

        got = client.post(f"{base}/narration/cut", json={"start": 5.5, "end": 7.5})
        assert got.status_code == 200, got.text
        assert got.json()["data"]["removed"] == 2.0
        assert len(_loud(root / task_id / "audio.mp3")) == 3

        undone = client.post(f"{base}/history/undo")
        assert undone.status_code == 200, undone.text
        assert undone.json()["data"]["narration"] is True
        _near(_loud(root / task_id / "audio.mp3"),
              [(0.0, 2.0), (2.4, 4.0), (6.0, 7.0), (9.0, 12.0)])

    def test_a_refusal_is_said(self, client, video):
        _, task_id = video
        got = client.post(f"/api/v1/tasks/{task_id}/narration/cut",
                          json={"start": 3, "end": 3})
        assert got.status_code == 400 and "nothing between" in got.text


class TestThePage:
    def test_ctrl_b_cuts_the_voice_when_the_voice_is_selected(self):
        split = JS.split("function splitAtPlayhead() {")[1].split("\n}\n")[0]
        assert "if (voiceIsSelected()) { cutVoiceAtPlayhead(); return; }" in split
        assert split.index("voiceIsSelected()") < split.index("sceneUnderPlayhead()")
        assert 'ctrl && key === "b") splitAtPlayhead()' in JS
        chosen = CUT.split("function voiceIsSelected() {")[1].split("\n}\n")[0]
        assert "pickedVoicePart()" in chosen and "selectedLine()" in chosen

    def test_there_is_a_button_for_it_too(self):
        assert 'id="cut-voice"' in HTML
        assert 'cutButton.addEventListener("click", cutVoiceAtPlayhead)' in CUT
        assert HTML.index('src="editor-cut.js"') < HTML.index('src="editor.js"')
        assert "initVoiceCuts();" in JS

    def test_the_cuts_stay_where_they_are_after_a_delete(self):
        delete = CUT.split("function deleteVoicePart() {")[1].split(NL + "}" + NL)[0]
        assert "voiceCut.adopt = true;" in delete
        assert "voiceCut.times =" not in delete and "state.playhead =" not in delete

    def test_a_cut_is_kept_on_the_page_and_writes_nothing(self):
        cut = CUT.split("function cutVoiceAtPlayhead() {")[1].split("\n}\n")[0]
        assert "cuts.push(at);" in cut and "call(" not in cut

    def test_a_press_on_the_voice_chooses_the_part_between_two_cuts(self):
        click = JS.split('bar.addEventListener("pointerdown"')[1].split("});")[0]
        # Selecting a line does not move the playhead: Ctrl+B cuts where it is.
        assert "state.playhead =" not in click and "scrubTo(" not in click
        assert "pickVoicePart(pressed);" in click
        part = CUT.split("function voicePartAt(time) {")[1].split("\n}\n")[0]
        assert "if (!cuts.length) return null;" in part

    def test_delete_takes_the_chosen_part_out_before_anything_else(self):
        keys = JS.split('key === "Delete" || key === "Backspace") {')[1].split("ArrowLeft")[0]
        assert keys.index("deleteVoicePart()") < keys.index("deleteSelectedDirection()")
        delete = CUT.split("function deleteVoicePart() {")[1].split("\n}\n")[0]
        assert "if (!part) return false;" in delete
        assert "/narration/cut`" in delete
        assert '"take=" + Date.now()' in delete and "ui.narration.src =" in delete

    def test_choosing_something_on_another_track_lets_go_of_the_part(self):
        start = CUT.split("function initVoiceCuts() {")[1]
        assert "!ui.audioTrack.contains(node)" in start and "clearVoicePart();" in start

    def test_undo_plays_the_recording_that_was_put_back(self):
        step = JS.split("async function stepHistory(direction) {")[1].split("\n}\n")[0]
        assert "if (data && data.narration) {" in step
        assert "forgetVoiceCuts();" in step and '"take=" + Date.now()' in step

    def test_the_part_is_in_the_right_hand_panel(self):
        panel = JS.split("function drawInspector() {")[1].split("const scene =")[0]
        assert "if (drawVoicePartGroup(false)) return;" in panel
        line = JS.split("function drawLinePanel(line) {")[1].split("\n}\n")[0]
        assert line.index("drawVoicePartGroup(true);") < line.index("drawLinesPanel()")
        group = CUT.split("function drawVoicePartGroup(withLine) {")[1].split("\n}\n")[0]
        assert '"Delete this part"' in group and '"Play it"' in group


class TestTakingALineOutCanBeUndone:
    """A line deleted with "Delete this line" was gone for good: the user
    pressed Ctrl+Z and other steps were undone instead."""

    def test_undo_puts_the_line_back(self, video):
        from app.services import narration_retake

        root, task_id = video
        state = TestUndo()._state
        before = state(root, task_id)
        narration_retake.remove(task_id, 1)
        assert state(root, task_id) != before
        assert edit_history.state(task_id)["undo_label"] == "Delete narration line"

        assert scene_editor.undo(task_id)["narration"] is True
        assert state(root, task_id) == before

    def test_the_page_says_so(self):
        assert "This cannot be undone" not in JS and "It cannot be undone" not in JS
