"""The shape of a sound, drawn on the editor's timeline; and snapping.

Pinned here:

* the shape is the loudest moment of each fortieth of a second, against the
  loudest the file gets, so a quiet recording still reads;
* it is decoded once and kept until the file changes;
* the page draws only what is in view (a long video at full zoom is wider
  than a canvas can be), and reads the narration again when it is recorded
  again or a pause is spliced in;
* dragging snaps to the edges of what is on the timeline, can be turned off,
  and is let go of with Alt.
"""

import json
from pathlib import Path
from unittest.mock import patch

import numpy as np
import pytest
from fastapi.testclient import TestClient

from app import asgi
from app.services import narration_pauses, waveform
from app.services import state as sm
from app.utils import utils

from test.services.test_narration_pauses import (  # noqa: F401 - fixtures
    RATE,
    _task,
    _voice,
    task_root,
)

PAGE = Path(__file__).resolve().parents[2] / "resource/public/editor"
WAVE = (PAGE / "editor-wave.js").read_text(encoding="utf-8").replace("\r\n", "\n")
SNAP = (PAGE / "editor-snap.js").read_text(encoding="utf-8").replace("\r\n", "\n")
BY_HAND = (PAGE / "editor-direction.js").read_text(encoding="utf-8").replace("\r\n", "\n")
EDITOR = (PAGE / "editor.js").read_text(encoding="utf-8").replace("\r\n", "\n")
HTML = (PAGE / "index.html").read_text(encoding="utf-8").replace("\r\n", "\n")


def _function(name, source):
    return source.split(f"function {name}(")[1].split("\n}\n")[0]


@pytest.fixture
def cache(tmp_path, monkeypatch):
    real = utils.storage_dir

    def storage(sub_dir="", create=False):
        if sub_dir.startswith("cache"):
            target = tmp_path / sub_dir
            if create:
                target.mkdir(parents=True, exist_ok=True)
            return str(target)
        return real(sub_dir, create)

    monkeypatch.setattr(utils, "storage_dir", storage)
    return tmp_path


class TestTheShape:
    def test_it_is_forty_numbers_a_second_from_0_to_100(self):
        samples = np.zeros(8000 * 2, dtype=np.int16)
        samples[8000:] = 12000
        found = waveform.shape(samples, 8000)
        assert len(found) == 2 * waveform.PER_SECOND
        assert set(found[:40]) == {0} and set(found[40:]) == {100}

    def test_a_quiet_recording_still_reads(self):
        samples = np.zeros(8000, dtype=np.int16)
        samples[4000:] = 300
        assert max(waveform.shape(samples, 8000)) == 100

    def test_silence_is_flat_and_nothing_is_nothing(self):
        assert set(waveform.shape(np.zeros(8000, dtype=np.int16), 8000)) == {0}
        assert waveform.shape(np.zeros(0, dtype=np.int16), 8000) == []


class TestAFile:
    def test_it_shows_where_the_lines_are_spoken(self, task_root, cache):
        task_id = _task(task_root)
        found = waveform.peaks(str(task_root / task_id / "audio.mp3"))

        assert found["per_second"] == 40
        assert found["duration"] == pytest.approx(13.0, abs=0.15)
        at = lambda seconds: found["peaks"][int(seconds * 40)]  # noqa: E731
        # Spoken from 0 to 2 and from 2.4 to 4; silent between and after.
        assert at(1.0) > 60 and at(3.0) > 60
        assert at(2.2) < 10 and at(5.0) < 10

    def test_it_is_decoded_once(self, task_root, cache):
        task_id = _task(task_root)
        path = str(task_root / task_id / "audio.mp3")
        first = waveform.peaks(path)
        with patch.object(waveform, "_decode", side_effect=AssertionError("again")):
            assert waveform.peaks(path) == first

    def test_a_file_that_changed_is_read_again(self, task_root, cache):
        task_id = _task(task_root)
        path = task_root / task_id / "audio.mp3"
        before = waveform.peaks(str(path))
        longer = np.concatenate([_voice(), _voice()])
        narration_pauses._encode(longer, RATE, 128, str(path))
        assert waveform.peaks(str(path))["duration"] > before["duration"] * 1.8

    def test_what_cannot_be_read_says_so(self, task_root, cache):
        with pytest.raises(waveform.WaveformError, match="no sound file"):
            waveform.peaks(str(task_root / "nothing.mp3"))
        broken = task_root / "broken.mp3"
        broken.parent.mkdir(parents=True, exist_ok=True)
        broken.write_bytes(b"not sound")
        with pytest.raises(waveform.WaveformError, match="cannot be read"):
            waveform.peaks(str(broken))

    def test_over_http(self, task_root, cache):
        task_id = _task(task_root)
        sm.state.update_task(task_id, state=1)
        client = TestClient(asgi.app)

        found = client.get(f"/api/v1/tasks/{task_id}/waveform")
        assert found.status_code == 200, found.text
        assert len(found.json()["data"]["peaks"]) > 400
        assert client.get("/api/v1/music/no-such-track.mp3/waveform").status_code in (400, 404)


class TestThePageDrawsIt:
    def test_the_files_are_loaded_before_the_editor(self):
        for name in ("editor-wave.js", "editor-snap.js"):
            assert HTML.index(f'src="{name}"') < HTML.index('src="editor.js"')

    def test_only_what_is_in_view_is_drawn(self):
        drawn = _function("drawWave", WAVE)
        # The canvas is as wide as the window onto the timeline, and sits
        # where that window is scrolled to.
        assert "ui.scroll.clientWidth" in drawn and "ui.scroll.scrollLeft" in drawn
        assert 'ui.scroll.addEventListener("scroll"' in WAVE

    def test_both_tracks_have_one_and_are_drawn_with_the_tracks(self):
        assert "drawWaves();" in _function("drawVoice", EDITOR)
        assert "drawWaves();" in _function("drawMusicTrack", EDITOR)
        both = _function("drawWaves", WAVE)
        assert "ui.audioTrack" in both and "ui.musicLane" in both

    def test_a_narration_recorded_again_is_read_again(self):
        # The key is the address the player has, which changes with each take.
        assert "ui.narration.src" in _function("voiceWaveKey", WAVE)
        wanted = _function("wantWave", WAVE)
        assert "wave.key === key" in wanted

    def test_the_music_repeats_as_it_does_in_the_video(self):
        assert "% wave.data.peaks.length" in _function("drawWave", WAVE)


class TestSnapping:
    def test_it_snaps_to_what_is_on_the_timeline(self):
        points = _function("snapPoints", SNAP)
        for source in ("sceneOffsets()", "narration_segments", "state.playhead",
                       "state.limit", ".items", ".cards"):
            assert source in points, source

    def test_it_is_a_matter_of_pixels_not_seconds(self):
        snapped = _function("snapTime", SNAP)
        assert "SNAP_PIXELS / state.pxPerSecond" in snapped

    def test_it_can_be_turned_off_and_alt_lets_go(self):
        snapped = _function("snapTime", SNAP)
        assert "!state.snap" in snapped and "altKey" in snapped
        assert 'id="snap"' in HTML and "localStorage" in SNAP

    def test_dragging_direction_scrubbing_and_trimming_use_it(self):
        assert "snapSpan(" in _function("startDirectionDrag", BY_HAND)
        assert "snapTime(" in _function("startDirectionDrag", BY_HAND)
        assert "snapScrub(" in EDITOR
        assert "snapTime(" in _function("startTrim", EDITOR)

    def test_the_guide_goes_away_when_the_drag_ends(self):
        assert "hideSnapGuide();" in _function("startDirectionDrag", BY_HAND)
        assert "hideSnapGuide();" in _function("startTrim", EDITOR)
