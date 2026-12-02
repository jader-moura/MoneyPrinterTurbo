"""The sound, set on the timeline: the music's level and fades, and the level
of one impact or ambience.

Pinned here:

* the music's fades are kept with the video and go into the mix; a video made
  before there was a choice is mixed exactly as before;
* an impact or an ambience made by hand can be louder or quieter than usual,
  in the mix and (quieter) in the preview; one left alone changes nothing;
* the page: the level is a line to drag on the Music track, the fades are
  handles, and both are saved once, when the pointer is let go.
"""

from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app import asgi
from app.services import direction_items, direction_preview, finishing, scene_editor
from app.services import state as sm

from test.services.test_direction_items import _items, _words  # noqa: F401
from test.services.test_direction_preview import (  # noqa: F401 - fixtures
    _from_the_subtitles,
    _task,
    forgotten,
    task_root,
)

PAGE = Path(__file__).resolve().parents[2] / "resource/public/editor"
AUDIO = (PAGE / "editor-audio.js").read_text(encoding="utf-8").replace("\r\n", "\n")
BY_HAND = (PAGE / "editor-direction.js").read_text(encoding="utf-8").replace("\r\n", "\n")
EDITOR = (PAGE / "editor.js").read_text(encoding="utf-8").replace("\r\n", "\n")
HTML = (PAGE / "index.html").read_text(encoding="utf-8").replace("\r\n", "\n")


def _function(name, source=AUDIO):
    return source.split(f"function {name}(")[1].split("\n}\n")[0]


@pytest.fixture(autouse=True)
def timed_from_the_subtitles():
    with _from_the_subtitles():
        yield


def _graph(**more):
    return finishing.mix_graph(
        duration=60.0, voice_gain=0.0, music_gain=-3.0, **more)


class TestTheMusicsFades:
    def test_left_alone_the_mix_is_what_it_was(self):
        assert _graph() == _graph(music_fade_in=0.0, music_fade_out=3.0)
        assert "afade=t=out:st=57.000:d=3.000" in _graph()
        assert "afade=t=in" not in _graph()

    def test_they_go_into_the_mix(self):
        graph = _graph(music_fade_in=4.0, music_fade_out=8.0)
        assert "afade=t=in:st=0:d=4.000" in graph
        assert "afade=t=out:st=52.000:d=8.000" in graph

    def test_no_fade_out_is_no_fade_out(self):
        assert "afade=t=out" not in _graph(music_fade_out=0.0)

    def test_neither_is_longer_than_half_the_video(self):
        graph = finishing.mix_graph(
            duration=10.0, voice_gain=0.0, music_gain=0.0,
            music_fade_in=20.0, music_fade_out=20.0)
        assert "afade=t=in:st=0:d=5.000" in graph
        assert "afade=t=out:st=5.000:d=5.000" in graph

    def test_under_a_cold_open_score_the_music_still_comes_in_after_the_title(self):
        graph = _graph(music_fade_in=4.0, score=(2, -3.0, 15.0))
        assert "afade=t=in:st=0" not in graph and "adelay=" in graph

    def test_they_are_kept_with_the_video(self, task_root):
        task_id = _task(task_root, directions=None)
        assert scene_editor.background_music(task_id)["fade_out"] == 3.0

        found = scene_editor.set_background_music(task_id, fade_in=2.5, fade_out=6)
        assert (found["fade_in"], found["fade_out"]) == (2.5, 6.0)
        params = scene_editor.load_params(task_id)
        assert finishing._fade_seconds(params, "bgm_fade_in", 0.0) == 2.5
        assert finishing._fade_seconds(params, "bgm_fade_out", 3.0) == 6.0

    def test_one_that_makes_no_sense_is_refused(self, task_root):
        task_id = _task(task_root, directions=None)
        with pytest.raises(scene_editor.SceneError, match="between 0 and 20"):
            scene_editor.set_background_music(task_id, fade_in=45)
        with pytest.raises(scene_editor.SceneError, match="between 0 and 20"):
            scene_editor.set_background_music(task_id, fade_out=-1)

    def test_over_http(self, task_root):
        task_id = _task(task_root, directions=None)
        sm.state.update_task(task_id, state=1)
        client = TestClient(asgi.app)
        changed = client.put(
            f"/api/v1/tasks/{task_id}/music", json={"fade_in": 1.5})
        assert changed.status_code == 200, changed.text
        assert changed.json()["data"]["fade_in"] == 1.5
        assert changed.json()["data"]["fade_out"] == 3.0


class TestTheLevelOfOnePiece:
    def test_an_impact_made_quieter_is_quieter_in_the_mix(self, task_root):
        task_id = _task(task_root, directions=None)
        direction_items.add(task_id, "impact", 6.0)
        found = direction_items.add(task_id, "impact", 9.0, level=-6)

        assert found["hit_levels"] == [0.0, -6.0]
        rendered = finishing.directed_as_made(
            str(task_root / task_id), None, _words(task_root, task_id), found["duration"])
        ((at, gain),) = rendered.hit_gains.items()
        assert (at, gain) == (pytest.approx(9.0, abs=0.002), -6.0)
        graph = finishing.mix_graph(
            duration=30.0, voice_gain=0.0, music_gain=None, hits=(1, rendered.hits),
            hit_gains=[rendered.hit_gains.get(at, 0.0) for at in rendered.hits])
        first, second = [part for part in graph.split(";") if "adelay=" in part]
        assert "dB" not in first and "volume=-6.00dB" in second

    def test_ambience_comes_into_the_mix_by_its_level(self, task_root):
        task_id = _task(task_root, directions=None)
        direction_items.add(task_id, "ambience", 0.5, 4.0, sound="wind")
        found = direction_items.add(task_id, "ambience", 9.0, 12.0, sound="wind", level=-9)

        rendered = finishing.directed_as_made(
            str(task_root / task_id), None, _words(task_root, task_id), found["duration"])
        assert [(kind, level) for kind, level, _ in rendered.bed_groups] == [
            ("wind", -9.0), ("wind", 0.0)]
        # The preview still has every window of the kind.
        assert len(rendered.beds["wind"]) == 2
        graph = finishing.mix_graph(
            duration=30.0, voice_gain=0.0, music_gain=None,
            beds=[(1, rendered.bed_groups[0][2], -9.0), (2, rendered.bed_groups[1][2], 0.0)])
        quiet, usual = [part for part in graph.split(";") if "[amb" in part and ":a]" in part]
        assert "volume=-9.00dB" in quiet and "dB" not in usual

    def test_a_plans_ambience_is_mixed_as_before(self):
        usual = finishing.mix_graph(
            duration=30.0, voice_gain=0.0, music_gain=None, beds=[(1, [(2.0, 8.0)])])
        assert usual == finishing.mix_graph(
            duration=30.0, voice_gain=0.0, music_gain=None, beds=[(1, [(2.0, 8.0)], 0.0)])

    def test_set_back_to_usual_it_is_not_kept(self, task_root):
        task_id = _task(task_root, directions=None)
        (item,) = _items(direction_items.add(task_id, "impact", 6.0, level=-6))
        assert item["level"] == -6.0
        (again,) = _items(direction_items.change(task_id, item["id"], level=0))
        assert "level" not in again

    def test_only_what_makes_a_sound_has_one_and_within_reason(self, task_root):
        task_id = _task(task_root, directions=None)
        with pytest.raises(direction_items.DirectionError, match="between -18 and \\+6 dB"):
            direction_items.add(task_id, "impact", 6.0, level=30)
        (stat,) = _items(direction_items.add(task_id, "stat", 6.0, figure="9", level=-6))
        assert "level" not in stat


class TestThePage:
    def test_its_file_is_loaded_before_the_editor(self):
        assert HTML.index('src="editor-audio.js"') < HTML.index('src="editor.js"')
        assert "decorateMusicBar(bar);" in _function("drawMusicTrack", EDITOR)

    def test_the_level_is_dragged_and_saved_when_let_go(self):
        bar = _function("decorateMusicBar")
        moving, released = bar.split("const onUp = () => {")[:2]
        assert "saveMusicSetting" not in moving.split("level.addEventListener")[1]
        assert "saveMusicSetting({ volume }" in released
        # Heard while it is dragged.
        assert "applyMusicLevel();" in bar

    def test_the_fades_are_handles_at_each_end(self):
        bar = _function("decorateMusicBar")
        assert '{ fade_in: seconds } : { fade_out: seconds }' in bar
        assert 'dragFade(fadeIn, "in");' in bar and 'dragFade(fadeOut, "out");' in bar

    def test_a_drag_does_not_open_the_sound_panel(self):
        assert 'node.addEventListener("click", quiet)' in _function("decorateMusicBar")

    def test_music_from_elsewhere_is_left_alone(self):
        assert "music.external" in _function("decorateMusicBar")
        assert "!music.external" in _function("musicEditable")

    def test_the_preview_plays_the_fades_and_the_levels(self):
        assert "musicFade(state.playhead)" in _function("applyMusicLevel", EDITOR)
        assert "bedLevelAt(bed.kind, at)" in _function("soundDirection", EDITOR)
        assert "levelFactor((found.hit_levels || [])[number])" in EDITOR
        # A player cannot go above its full volume.
        assert "Math.min(1," in _function("levelFactor")

    def test_an_impact_and_an_ambience_have_a_level_in_their_panel(self):
        panel = _function("drawDirectionItemPanel", BY_HAND)
        # An impact, an ambience and a sound effect.
        assert panel.count("drawLevelField(says, item);") == 3
        saved = _function("saveDirectionItem", BY_HAND)
        assert saved.count("level: Number(item.level) || 0") == 3
