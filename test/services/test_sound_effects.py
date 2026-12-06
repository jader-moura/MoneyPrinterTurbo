"""Sound effects on the timeline: a catalogue to choose from.

Pinned here:

* every sound the app makes is real sound: the length it says, no clicks at
  its ends, at its own level, and loudest where it says it lands (a riser at
  its end, a boom at its start);
* a recorded file dropped in the folder is offered, grouped by its folder,
  with the notes written beside it, and brought to a common level;
* a sound is placed by its point: the render starts it early by as much as
  it leads up to that point;
* the page lists them by group, plays one before it is used, and plays them
  in the preview.
"""

import json
from pathlib import Path
from unittest.mock import patch

import numpy as np
import pytest
from fastapi.testclient import TestClient

from app import asgi
from app.services import direction_items, finishing, narration_pauses, sound_effects
from app.services import state as sm
from app.utils import utils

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


def _function(name, source=AUDIO):
    return source.split(f"function {name}(")[1].split("\n}\n")[0]


@pytest.fixture(autouse=True)
def storage(tmp_path, monkeypatch):
    """The sounds folder and the caches are this test's own."""
    real = utils.storage_dir

    def fake(sub_dir="", create=False):
        if sub_dir.startswith(("sfx", "cache")):
            target = tmp_path / "storage" / sub_dir
            if create:
                target.mkdir(parents=True, exist_ok=True)
            return str(target)
        return real(sub_dir, create)

    monkeypatch.setattr(utils, "storage_dir", fake)
    with _from_the_subtitles():
        yield tmp_path / "storage"


def _recorded(storage, relative, seconds=1.0, level=3000):
    path = storage / "sfx" / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    time = np.arange(int(seconds * 24000)) / 24000
    samples = (level * np.sin(2 * np.pi * 440 * time)).astype(np.int16)[:, None]
    narration_pauses._encode(samples, 24000, 128, str(path))
    return path


class TestTheSoundsMadeHere:
    @pytest.mark.parametrize("name", list(sound_effects.MADE))
    def test_it_is_the_sound_it_says_it_is(self, name):
        _label, _group, seconds, lands, peak, _make = sound_effects.MADE[name]
        sound = sound_effects.made(name)

        assert sound.shape == (int(seconds * sound_effects.RATE), 2)
        assert np.isfinite(sound).all()
        assert 20 * np.log10(np.abs(sound).max()) == pytest.approx(peak, abs=0.1)
        # It is not silence, and it does not end on a click.
        assert np.sqrt(np.mean(sound ** 2)) > 10 ** (-60 / 20)
        assert np.abs(sound[-1]).max() < 0.02
        assert 0.0 <= lands <= seconds

    @pytest.mark.parametrize("name", ["riser_short", "riser_long", "reverse_swell"])
    def test_what_leads_in_is_loudest_at_its_end(self, name):
        sound = np.abs(sound_effects.made(name)).max(axis=1)
        seconds = sound_effects.MADE[name][2]
        assert sound_effects.MADE[name][3] == seconds
        assert np.argmax(sound) / sound_effects.RATE > 0.9 * seconds
        # And quiet where it begins.
        assert sound[: sound_effects.RATE // 4].max() < 0.2 * sound.max()

    @pytest.mark.parametrize("name", ["sub_drop", "boom", "braam", "heartbeat"])
    def test_what_lands_on_the_moment_is_there_at_once(self, name):
        sound = np.abs(sound_effects.made(name)).max(axis=1)
        assert sound_effects.MADE[name][3] == 0.0
        assert sound[: sound_effects.RATE // 4].max() > 0.5 * sound.max()

    def test_a_whoosh_peaks_where_it_lands(self):
        sound = np.abs(sound_effects.made("whoosh")).max(axis=1)
        lands = sound_effects.MADE["whoosh"][3]
        assert np.argmax(sound) / sound_effects.RATE == pytest.approx(lands, abs=0.12)

    def test_it_is_the_same_every_time(self):
        assert np.array_equal(sound_effects.made("riser_short"),
                              sound_effects.made("riser_short"))

    def test_it_is_written_once_as_a_file_to_play(self, storage):
        path = sound_effects.made_file("boom")
        assert Path(path).is_file() and Path(path).stat().st_size > 100_000
        with patch.object(sound_effects, "made", side_effect=AssertionError("again")):
            assert sound_effects.made_file("boom") == path


class TestRecordedFiles:
    def test_a_file_in_the_folder_is_offered_grouped_by_its_folder(self, storage):
        _recorded(storage, "real world/door_knock.mp3", seconds=1.2)
        (found,) = [s for s in sound_effects.catalogue() if s["source"] == "file"]

        assert found["name"] == "file:real world/door_knock.mp3"
        assert (found["label"], found["group"]) == ("Door knock", "Real world")
        assert found["seconds"] == pytest.approx(1.2, abs=0.1) and found["lands"] == 0.0
        # Nothing about where it is on the disk goes to the page.
        assert "path" not in found

    def test_the_notes_beside_it_name_it_and_say_where_it_lands(self, storage):
        path = _recorded(storage, "rise.mp3", seconds=2.0)
        (path.parent / "sounds.json").write_text(json.dumps({"rise.mp3": {
            "label": "Tension rise", "group": "Movement", "lands": 2.0,
            "credit": "Someone (CC0)"}}), encoding="utf-8")
        (found,) = [s for s in sound_effects.catalogue() if s["source"] == "file"]

        assert (found["label"], found["group"]) == ("Tension rise", "Movement")
        assert found["lands"] == pytest.approx(2.0, abs=0.1)
        assert found["credit"] == "Someone (CC0)"

    def test_a_quiet_one_and_a_hot_one_come_to_the_same_level(self, storage):
        _recorded(storage, "quiet.mp3", level=800)
        _recorded(storage, "hot.mp3", level=28000)
        gains = {s["label"]: s["gain_db"] for s in sound_effects.catalogue()
                 if s["source"] == "file"}
        assert gains["Quiet"] > 0 and gains["Hot"] < -5
        # A quiet one is not turned up past where its hiss comes up with it.
        assert gains["Quiet"] <= sound_effects.FILE_BOOST_DB
        assert gains["Hot"] == pytest.approx(
            sound_effects.FILE_RMS_DB - 20 * np.log10(28000 / 32768 / np.sqrt(2)), abs=1.5)

    def test_a_steady_sound_is_held_under_by_its_average_not_its_peak(self, storage):
        """A rain is all average and a knock is all peak: levelled by the
        peak alone, the rain would come out far louder than the knock."""
        _recorded(storage, "steady.mp3", seconds=2.0, level=6000)
        path = storage / "sfx" / "knock.mp3"
        samples = np.zeros((48000, 1), dtype=np.int16)
        samples[2000:2200, 0] = 6000
        narration_pauses._encode(samples, 24000, 128, str(path))
        gains = {s["label"]: s["gain_db"] for s in sound_effects.catalogue()
                 if s["source"] == "file"}
        assert gains["Steady"] < gains["Knock"] - 6

    def test_a_group_is_listed_once(self, storage):
        _recorded(storage, "tension/pulse.mp3")
        groups = [s["group"] for s in sound_effects.catalogue()]
        assert groups.count("Tension") == sum(1 for g in groups if g == "Tension")
        # Every entry of a group sits together.
        assert groups == sorted(groups, key=groups.index)
        assert [s["name"] for s in sound_effects.catalogue() if s["group"] == "Tension"][-1]             == "file:tension/pulse.mp3"

    def test_what_is_not_sound_is_left_out_not_fatal(self, storage):
        _recorded(storage, "fine.mp3")
        (storage / "sfx" / "broken.mp3").write_bytes(b"not sound")
        (storage / "sfx" / "notes.txt").write_text("hello", encoding="utf-8")
        assert [s["label"] for s in sound_effects.catalogue() if s["source"] == "file"] == ["Fine"]

    def test_the_sounds_made_here_come_first(self, storage):
        _recorded(storage, "mine.mp3")
        names = [s["name"] for s in sound_effects.catalogue()]
        assert names[: len(sound_effects.MADE)] == list(sound_effects.MADE)
        assert names[-1] == "file:mine.mp3"

    def test_a_name_that_is_not_in_the_catalogue_says_so(self, storage):
        with pytest.raises(sound_effects.SoundEffectError, match="no such sound effect"):
            sound_effects.known("file:../../secrets.mp3")


class TestOnTheTimeline:
    def test_it_is_placed_by_its_point(self, task_root):
        task_id = _task(task_root, directions=None)
        found = direction_items.add(task_id, "effect", 9.0, sound="riser_short", level=-3)

        (item,) = _items(found, "effect")
        assert item["start"] == pytest.approx(9.0, abs=0.002)
        assert (item["label"], item["seconds"], item["lands"]) == ("Riser, 2 seconds", 2.0, 2.0)
        (effect,) = found["effects"]
        # The riser ends on the moment: it starts two seconds before it.
        assert (effect["at"], effect["start"]) == (
            pytest.approx(9.0, abs=0.002), pytest.approx(7.0, abs=0.002))
        assert effect["level"] == -3.0

    def test_it_can_be_cut_shorter_and_let_out_again(self, task_root):
        task_id = _task(task_root, directions=None)
        found = direction_items.add(task_id, "effect", 9.0, sound="riser_short")
        (item,) = _items(found, "effect")
        assert item["heard"] == 2.0 and "length" not in item

        found = direction_items.change(task_id, item["id"], length=0.8)
        (item,) = _items(found, "effect")
        assert (item["length"], item["heard"], item["seconds"]) == (0.8, 0.8, 2.0)
        assert found["effects"][0]["heard"] == 0.8
        # Its level changed: the cut is kept.
        found = direction_items.change(
            task_id, item["id"], sound="riser_short", level=-2)
        assert _items(found, "effect")[0]["heard"] == 0.8
        # Its whole length, or 0, is no cut.
        found = direction_items.change(task_id, item["id"], length=5)
        assert "length" not in _items(found, "effect")[0]
        direction_items.change(task_id, item["id"], length=0.8)
        found = direction_items.change(task_id, item["id"], length=0)
        assert _items(found, "effect")[0]["heard"] == 2.0

    def test_another_sound_starts_whole_and_a_cut_has_a_shortest(self, task_root):
        task_id = _task(task_root, directions=None)
        found = direction_items.add(task_id, "effect", 9.0, sound="riser_short")
        (item,) = _items(found, "effect")
        found = direction_items.change(task_id, item["id"], length=0.01)
        assert _items(found, "effect")[0]["length"] == finishing.EFFECT_SHORTEST
        found = direction_items.change(task_id, item["id"], sound="whoosh")
        assert "length" not in _items(found, "effect")[0]
        with pytest.raises(direction_items.DirectionError, match="under 0"):
            direction_items.change(task_id, item["id"], length=-1)

    def test_the_render_stops_a_cut_one_on_a_fade(self):
        graph = finishing.mix_graph(
            duration=30.0, voice_gain=0.0, music_gain=None,
            effects=[(1, [6.0, 9.0], [0.0, 0.0], [0.8, 0.0])])
        assert "[raw1x0]atrim=duration=0.800,afade=t=out:st=0.720:d=0.080,adelay=6000" in graph
        assert "[raw1x1]adelay=9000" in graph

    def test_the_render_starts_it_early_and_at_its_level(self, task_root):
        task_id = _task(task_root, directions=None)
        direction_items.add(task_id, "effect", 9.0, sound="riser_short", level=-3)
        found = direction_items.add(task_id, "effect", 6.0, sound="boom")

        rendered = finishing.directed_as_made(
            str(task_root / task_id), None, _words(task_root, task_id), found["duration"])
        assert [(round(at, 2), name, level) for at, name, level in rendered.effects] == [
            (6.0, "boom", 0.0), (9.0, "riser_short", -3.0)]
        graph = finishing.mix_graph(
            duration=30.0, voice_gain=0.0, music_gain=None,
            effects=[(1, [6.0], [0.0]), (2, [7.0], [-3.0])])
        boom, riser = [part for part in graph.split(";") if "adelay=" in part]
        assert "adelay=6000:all=1" in boom and "dB" not in boom
        assert "adelay=7000:all=1,volume=-3.00dB" in riser

    def test_one_put_too_early_to_lead_in_starts_with_the_video(self, task_root):
        task_id = _task(task_root, directions=None)
        found = direction_items.add(task_id, "effect", 1.0, sound="riser_long")
        assert found["effects"][0]["start"] == 0.0

    def test_it_has_to_be_one_of_the_catalogue(self, task_root):
        task_id = _task(task_root, directions=None)
        with pytest.raises(direction_items.DirectionError, match="from the list"):
            direction_items.add(task_id, "effect", 6.0, sound="kazoo")
        with pytest.raises(direction_items.DirectionError, match="from the list"):
            direction_items.add(task_id, "effect", 6.0)

    def test_a_video_with_none_is_mixed_as_before(self):
        usual = finishing.mix_graph(duration=30.0, voice_gain=0.0, music_gain=-3.0)
        assert usual == finishing.mix_graph(
            duration=30.0, voice_gain=0.0, music_gain=-3.0, effects=[])

    def test_one_whose_file_was_taken_away_is_shown_to_be_changed(self, task_root, storage):
        path = _recorded(storage, "mine.mp3")
        task_id = _task(task_root, directions=None)
        direction_items.add(task_id, "effect", 6.0, sound="file:mine.mp3")
        path.unlink()

        found = finishing.hand_items(
            str(task_root / task_id), None, _words(task_root, task_id), 30.0)
        assert found[0]["missing"] and found[0]["label"] == "missing sound"

    def test_over_http(self, task_root):
        task_id = _task(task_root, directions=None)
        sm.state.update_task(task_id, state=1)
        client = TestClient(asgi.app)

        listed = client.get("/api/v1/sound-effects").json()["data"]
        assert [s["name"] for s in listed["sounds"]][:2] == ["whoosh", "whoosh_long"]
        heard = client.get("/api/v1/sound-effects/play", params={"name": "whoosh"})
        assert heard.status_code == 200 and heard.content[:4] == b"RIFF"
        assert client.get(
            "/api/v1/sound-effects/play", params={"name": "nope"}).status_code == 404
        made = client.post(
            f"/api/v1/tasks/{task_id}/direction/items",
            json={"kind": "effect", "time": 6.0, "sound": "whoosh"})
        assert made.status_code == 200, made.text
        assert made.json()["data"]["effects"][0]["label"] == "Whoosh"


class TestThePage:
    def test_the_menu_offers_it_and_the_panel_lists_the_catalogue(self):
        assert 'kind: "effect"' in BY_HAND
        panel = _function("drawDirectionItemPanel", BY_HAND)
        assert "drawSoundPicker(says, item" in panel
        picker = _function("drawSoundPicker")
        assert "sound.group !== group" in picker and "auditionSound(sound.name)" in picker

    def test_listening_stops_the_video_so_the_sound_is_heard_alone(self):
        assert "if (state.playing) stop();" in _function("auditionSound")

    def test_your_own_files_are_found_again_without_a_reload(self):
        assert "loadSoundEffects(true)" in _function("drawSoundPicker")

    def test_the_clip_starts_before_its_point_by_what_leads_in(self):
        drawn = _function("drawDirectionItems", BY_HAND)
        assert "tx(item.start - lead)" in drawn and "sfx-point" in drawn
        assert "Number(mark.dataset.lead)" in _function("startDirectionDrag", BY_HAND)

    def test_the_preview_plays_them_from_where_the_playhead_finds_them(self):
        assert "playEffects(found, before, at);" in _function("soundDirection", EDITOR)
        played = _function("playEffects")
        assert "effect.start > before && effect.start <= at" in played
        assert "audio.currentTime = Math.max(0, into)" in played
        assert "stopEffects();" in _function("quietDirection", EDITOR)
