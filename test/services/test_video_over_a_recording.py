"""A video made over a recording that already exists: a police interview, an
emergency call.

The sound is taken from the parts of a YouTube video the user names, it is
used as the recording in place of a narrator, and the script's lines are timed
against it by listening, so each picture is on screen while its words are said.
"""

import os
import subprocess
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from app.config import config
from app.services import footage, new_video, recording
from app.services import task as tm
from app.utils import utils
from app.utils.subtitle_reader import file_to_subtitles

ROOT = Path(__file__).resolve().parents[2]
EDITOR = ROOT / "resource" / "public" / "editor"
JS = (EDITOR / "editor.js").read_text(encoding="utf-8").replace("\r\n", "\n")
VIDEO = "dQw4w9WgXcQ"
ADDRESS = f"https://www.youtube.com/watch?v={VIDEO}"


class TestTheParts:
    @pytest.mark.parametrize("written, parts", [
        ("19:36-23:20", [(1176.0, 1400.0)]),
        ("19:36-23:20, 24:02-26:05", [(1176.0, 1400.0), (1442.0, 1565.0)]),
        ("19:36 – 23:20; 1:02:00 to 1:02:30", [(1176.0, 1400.0), (3720.0, 3750.0)]),
        ("90-100\n10-20", [(90.0, 100.0), (10.0, 20.0)]),
        ([["0:10", "0:20"]], [(10.0, 20.0)]),
    ])
    def test_parts_are_read_in_the_order_written(self, written, parts):
        assert footage.sound_parts(written) == parts

    @pytest.mark.parametrize("written", ["", "19:36", "23:20-19:36", "a-b", "1-2-3"])
    def test_what_is_not_a_part_is_refused(self, written):
        with pytest.raises(footage.FootageError):
            footage.sound_parts(written)

    def test_the_parts_together_cannot_be_longer_than_the_limit(self):
        with pytest.raises(footage.FootageError, match="at most 30 minutes"):
            footage.sound_parts("0:00-20:00, 30:00-45:00")

    def test_a_part_may_be_much_longer_than_a_clip_for_a_scene(self):
        assert footage.sound_parts("0:00-10:00") == [(0.0, 600.0)]


class TestFetchingTheSound:
    def _fake(self, calls):
        def download(address, begin, finish, folder, ffmpeg, sound=False):
            calls.append((address, begin, finish, sound))
            path = os.path.join(folder, "part.m4a")
            Path(path).write_bytes(b"sound")
            return path

        def join(sources, target, ffmpeg):
            calls.append(("join", [round(length, 3) for _, length in sources]))
            assert all(os.path.isfile(source) for source, _ in sources)
            Path(target).write_bytes(b"mp3")

        return download, join

    def test_each_part_is_fetched_as_sound_and_they_are_joined_in_order(self, tmp_path):
        calls = []
        download, join = self._fake(calls)
        with patch.object(footage, "_download", side_effect=download), \
                patch.object(footage, "_join_sound", side_effect=join), \
                patch.object(footage.utils, "get_ffmpeg_binary", return_value="ffmpeg"):
            got = footage.fetch_sound(ADDRESS, "2:00-2:30, 0:10-0:15", str(tmp_path))
        assert calls == [
            (ADDRESS, 120.0, 150.0, True), (ADDRESS, 10.0, 15.0, True),
            ("join", [30.0, 5.0]),
        ]
        assert os.path.basename(got).startswith(f"sound-{VIDEO}-")
        assert got.endswith(".mp3") and os.path.isfile(got)

    def test_the_same_parts_are_fetched_once(self, tmp_path):
        calls = []
        download, join = self._fake(calls)
        with patch.object(footage, "_download", side_effect=download), \
                patch.object(footage, "_join_sound", side_effect=join), \
                patch.object(footage.utils, "get_ffmpeg_binary", return_value="ffmpeg"):
            first = footage.fetch_sound(ADDRESS, "2:00-2:30", str(tmp_path))
            again = footage.fetch_sound(ADDRESS, "2:00-2:30", str(tmp_path))
            other = footage.fetch_sound(ADDRESS, "2:00-2:31", str(tmp_path))
        assert first == again != other
        assert len([call for call in calls if call[0] == "join"]) == 2

    def test_only_youtube_is_asked(self, tmp_path):
        with patch.object(footage, "_download") as download:
            with pytest.raises(footage.FootageError, match="not the address"):
                footage.fetch_sound("https://example.com/v.mp4", "0-5", str(tmp_path))
        download.assert_not_called()

    def test_sound_asks_for_no_picture(self):
        body = footage._download.__code__.co_consts
        assert "ba/b" in body

    def test_the_parts_come_out_as_one_recording_of_their_length(self, tmp_path):
        try:
            ffmpeg = utils.get_ffmpeg_binary()
            tones = []
            for name, pitch in (("a", 440), ("b", 660)):
                tone = str(tmp_path / f"{name}.wav")
                subprocess.run(
                    [ffmpeg, "-y", "-loglevel", "error", "-f", "lavfi", "-i",
                     f"sine=frequency={pitch}:duration=3", tone],
                    check=True, capture_output=True, timeout=60)
                tones.append(tone)
        except Exception:
            pytest.skip("ffmpeg is not available here")
        target = str(tmp_path / "joined.mp3")
        footage._join_sound([(tones[0], 2.0), (tones[1], 1.5)], target, ffmpeg)
        from app.services import voice

        assert voice.get_audio_duration(target) == pytest.approx(3.5, abs=0.15)


def _spoken(text, start=1.0, each=0.4, gap=0.1):
    heard, clock = [], start
    for word in text.split():
        if word == "|":          # nobody speaks for two seconds
            clock += 2.0
            continue
        heard.append((round(clock, 3), round(clock + each, 3), word))
        clock += each + gap
    return heard


class TestTimingTheScript:
    def test_each_line_takes_the_time_of_its_own_words(self):
        lines = ["He comes home", "I order us a pizza", "He goes to sleep"]
        spoken = _spoken("He comes home | I order us a pizza | He goes to sleep")
        timed, share = recording.timed_lines(lines, spoken)
        assert share == 1.0
        assert [line for _, _, line in timed] == lines
        assert timed[0][:2] == (1.0, 2.4)
        assert timed[1][0] == pytest.approx(4.5)
        assert timed[2][0] == pytest.approx(9.0)

    def test_words_the_script_leaves_out_cost_nothing(self):
        lines = ["He comes home", "He goes to sleep"]
        spoken = _spoken("um He comes uh home okay yeah | mhm He goes to sleep")
        timed, share = recording.timed_lines(lines, spoken)
        assert share == 1.0
        assert timed[0][0] == pytest.approx(1.5)        # after the "um"
        assert timed[1][0] == pytest.approx(7.0)        # after the "mhm"

    def test_a_misheard_word_keeps_its_place(self):
        lines = ["Laura goes to the store", "Nick is at work"]
        spoken = _spoken("Lora goes to the store | Mick is at work")
        timed, share = recording.timed_lines(lines, spoken)
        assert 0.7 < share < 1.0
        assert timed[0][0] == pytest.approx(1.0)
        assert timed[1][0] == pytest.approx(5.5)

    def test_a_line_nobody_heard_sits_between_its_neighbours(self):
        lines = ["He comes home", "Something inaudible entirely", "He goes to sleep"]
        spoken = _spoken("He comes home | He goes to sleep")
        timed, _ = recording.timed_lines(lines, spoken)
        assert timed[0][1] <= timed[1][0] < timed[1][1] <= timed[2][0]
        assert timed[2][0] == pytest.approx(4.5)

    def test_lines_never_overlap_and_there_is_one_per_line(self):
        lines = ["Yes", "Okay", "A hammer", "Yes", "Okay"]
        spoken = _spoken("yes okay a hammer")
        timed, _ = recording.timed_lines(lines, spoken, length=20.0)
        assert len(timed) == len(lines)
        for (_, end, _), (start, _, _) in zip(timed, timed[1:]):
            assert start >= end

    def test_the_script_is_written_as_one_cue_per_line(self, tmp_path):
        script = "He comes home. I order us a pizza,\nand he goes to sleep."
        spoken = _spoken("he comes home | i order us a pizza and he goes to sleep")
        target = str(tmp_path / "subtitle.srt")
        with patch.object(recording, "listen", return_value=spoken), \
                patch("app.services.voice.get_audio_duration", return_value=12.0):
            assert recording.time_the_script(script, "take.mp3", str(tmp_path), target)
        cues = file_to_subtitles(target)
        assert [text for _, _, text in cues] == recording.lines_of(script)
        assert len(cues) == 3
        assert cues[0][1].startswith("00:00:01,000")

    def test_a_scene_is_on_screen_from_its_first_word_to_the_next_scenes(self):
        scenes = [{"narration": "He comes home."}, {"narration": "He goes to sleep."}]
        spoken = _spoken("He comes home | He goes to sleep")
        windows, share = recording.scene_times(scenes, spoken, length=10.0)
        assert share == 1.0
        assert windows[0] == (1.0, pytest.approx(4.5))
        assert windows[1] == (pytest.approx(4.5), 10.0)


class TestTheVideoIsTimedAgainstItsRecording:
    """With an uploaded recording no voice gives the lines their times, so
    without this the pictures are spread evenly."""

    @pytest.fixture
    def made(self, tmp_path):
        params = SimpleNamespace(
            subtitle_enabled=True, subtitle_display_mode="sentence",
            custom_audio_file="custom-audio.mp3",
        )
        with patch.object(tm.utils, "task_dir", return_value=str(tmp_path)), \
                patch.dict(config.app, {"subtitle_provider": "edge"}):
            yield params, tmp_path

    def test_the_lines_are_timed_by_listening(self, made):
        params, folder = made
        spoken = _spoken("he comes home | he goes to sleep")
        with patch.object(tm.subtitle, "model_at_hand", return_value=True), \
                patch.object(recording, "listen", return_value=spoken) as listen, \
                patch("app.services.voice.get_audio_duration", return_value=9.0):
            got = tm.generate_subtitle(
                "t", params, "He comes home. He goes to sleep.", None, "take.mp3")
        assert got == os.path.join(str(folder), "subtitle.srt")
        assert [text for _, _, text in file_to_subtitles(got)] == [
            "He comes home", "He goes to sleep"]
        listen.assert_called_once()

    def test_it_also_happens_with_captions_off(self, made):
        params, _ = made
        params.subtitle_enabled = False
        with patch.object(tm.subtitle, "model_at_hand", return_value=True), \
                patch.object(recording, "listen",
                             return_value=_spoken("he comes home")), \
                patch("app.services.voice.get_audio_duration", return_value=9.0):
            got = tm.generate_subtitle("t", params, "He comes home.", None, "take.mp3")
        assert got and os.path.isfile(got)

    def test_no_model_is_downloaded_for_it(self, made):
        params, folder = made
        with patch.object(tm.subtitle, "model_at_hand", return_value=False), \
                patch.object(recording, "listen") as listen:
            got = tm.generate_subtitle("t", params, "He comes home.", None, "take.mp3")
        assert got == ""
        listen.assert_not_called()
        assert not os.path.exists(os.path.join(str(folder), "subtitle.srt"))

    def test_a_narrated_video_is_left_alone(self, made):
        params, _ = made
        params.custom_audio_file = ""
        with patch.object(tm.subtitle, "model_at_hand", return_value=True), \
                patch.object(recording, "listen") as listen:
            assert tm.generate_subtitle("t", params, "He comes home.", None, "a.mp3") == ""
        listen.assert_not_called()


class TestAVoiceThatGivesNoTimes:
    """Qwen3-TTS and the other voices that return only audio: each line's time
    was spread by its length, so a short line after a pause was placed where
    the next one is said ("de joelhos" played "três vezes por dia")."""

    SCRIPT = "Ele tinha sido pego orando, de joelhos, três vezes por dia."

    @pytest.fixture
    def made(self, tmp_path):
        from app.services import voice
        params = SimpleNamespace(
            subtitle_enabled=True, subtitle_display_mode="sentence",
            custom_audio_file="",
        )
        guessed = voice.populate_legacy_submaker_with_full_text(
            voice.SubMaker(), self.SCRIPT, 4.0)
        with patch.object(tm.utils, "task_dir", return_value=str(tmp_path)), \
                patch.dict(config.app, {"subtitle_provider": "edge"}):
            yield params, guessed

    def heard(self):
        return list((
                (0.0, 0.3, "Ele"), (0.3, 0.5, "tinha"), (0.5, 0.8, "sido"),
                (0.8, 1.0, "pego"), (1.0, 1.4, "orando"),
                (2.4, 2.6, "de"), (2.6, 3.0, "joelhos"),
                (3.1, 3.3, "três"), (3.3, 3.6, "vezes"), (3.6, 3.7, "por"),
                (3.7, 4.0, "dia"),
        ))

    def test_the_guess_is_marked_as_one(self, made):
        from app.services import voice
        _, guessed = made
        assert voice.times_estimated(guessed)
        assert not voice.times_estimated(voice.SubMaker())
        assert not voice.times_estimated(None)

    def test_the_lines_are_timed_by_listening(self, made):
        params, guessed = made
        with patch.object(tm.subtitle, "model_at_hand", return_value=True), \
                patch.object(recording, "listen", return_value=self.heard()), \
                patch("app.services.voice.get_audio_duration", return_value=4.0):
            got = tm.generate_subtitle("t", params, self.SCRIPT, guessed, "a.mp3")
        cues = file_to_subtitles(got)
        assert [text for _, _, text in cues] == [
            "Ele tinha sido pego orando", "de joelhos", "três vezes por dia"]
        start = cues[1][1].split(" --> ")[0]
        assert start == "00:00:02,400"

    def test_without_the_speech_model_the_guess_stays(self, made):
        params, guessed = made
        with patch.object(tm.subtitle, "model_at_hand", return_value=False), \
                patch.object(recording, "listen") as listen:
            got = tm.generate_subtitle("t", params, self.SCRIPT, guessed, "a.mp3")
        listen.assert_not_called()
        assert [text for _, _, text in file_to_subtitles(got)] == [
            "Ele tinha sido pego orando", "de joelhos", "três vezes por dia"]

    def test_a_voice_that_gives_its_times_is_not_listened_to(self, made):
        from app.services import voice
        params, guessed = made
        delattr(guessed, voice.ESTIMATED)
        with patch.object(tm.subtitle, "model_at_hand", return_value=True), \
                patch.object(recording, "listen") as listen:
            tm.generate_subtitle("t", params, self.SCRIPT, guessed, "a.mp3")
        listen.assert_not_called()

    def test_word_by_word_captions_are_left_alone(self, made):
        params, guessed = made
        params.subtitle_display_mode = "word_by_word"
        with patch.object(tm.subtitle, "model_at_hand", return_value=True), \
                patch.object(recording, "listen") as listen:
            tm.generate_subtitle("t", params, self.SCRIPT, guessed, "a.mp3")
        listen.assert_not_called()

    def test_a_narration_with_pauses_keeps_the_mark(self):
        from app.services import voice
        assert "setattr(combined_submaker, ESTIMATED, True)" in Path(
            voice.__file__).read_text(encoding="utf-8")


class TestInTheNewVideoForm:
    @pytest.fixture
    def staging(self, tmp_path):
        with patch.object(new_video, "_audio_staging_dir", return_value=str(tmp_path)):
            yield tmp_path

    def _fetch(self, address, parts, folder):
        path = os.path.join(folder, "sound-x.mp3")
        Path(path).write_bytes(b"mp3")
        return path

    def test_the_sound_is_set_aside_like_an_uploaded_recording(self, staging):
        with patch.object(footage, "fetch_sound", side_effect=self._fetch):
            got = new_video.stage_sound(ADDRESS, "19:36-23:20, 24:02-26:05")
        assert new_video.staged_audio(got["file"]) == str(staging / got["file"])
        assert got["file"].endswith(".mp3")
        assert got["seconds"] == 347.0
        assert got["name"] == f"YouTube {VIDEO}, 19:36–23:20 and 1 more (5:47)"

    def test_what_youtube_refuses_is_said_in_the_form(self, staging):
        with patch.object(footage, "fetch_sound",
                          side_effect=footage.FootageError("YouTube would not")):
            with pytest.raises(new_video.NewVideoError, match="YouTube would not"):
                new_video.stage_sound(ADDRESS, "0:10-0:20")

    def test_over_http(self, staging):
        from fastapi.testclient import TestClient

        from app import asgi

        client = TestClient(asgi.app)
        with patch.object(footage, "fetch_sound", side_effect=self._fetch):
            got = client.post("/api/v1/new-video/audio/youtube",
                              json={"url": ADDRESS, "parts": "0:10-0:20"})
            bad = client.post("/api/v1/new-video/audio/youtube",
                              json={"url": ADDRESS, "parts": "soon"})
        assert got.status_code == 200, got.text
        assert os.path.isfile(staging / got.json()["data"]["file"])
        assert bad.status_code == 400
        assert "not a part of the video" in bad.text

    def test_the_recording_field_can_take_it_from_youtube(self):
        assert 'if (field.kind === "audio") wrap.appendChild(soundFromYouTube(changed));' in JS
        body = JS.split("function soundFromYouTube(changed) {")[1].split("\n}\n")[0]
        assert 'call("POST", "/new-video/audio/youtube"' in body
        assert "changed(data.file, true);" in body
        assert "fresh.files[data.file] = data.name || data.file;" in body


class TestFindingTheParts:
    WORDS = [(1.0, "That"), (1.4, "evening"), (2.0, "Nick"), (2.5, "came"), (3.0, "home."),
             (20.0, ">>"), (20.1, "A"), (20.4, "hammer."), (21.0, ">>"), (21.2, "Okay.")]

    def _run(self, capsys, *more):
        with patch.object(footage, "captions", return_value=self.WORDS):
            assert recording.main([ADDRESS, "--captions", *more]) == 0
        return capsys.readouterr().out.splitlines()

    def test_the_captions_are_printed_with_their_times_a_speaker_at_a_time(self, capsys):
        lines = self._run(capsys)
        assert [line.strip() for line in lines] == [
            "0:01  That evening Nick came home.", "0:20  >> A hammer.", "0:21  >> Okay."]

    def test_only_the_lines_holding_a_word_asked_for(self, capsys):
        assert [line.strip() for line in self._run(capsys, "HAMMER")] == [
            "0:20  >> A hammer."]

    def test_a_video_without_captions_is_said_so(self, capsys):
        with patch.object(footage, "captions",
                          side_effect=footage.FootageError("no English captions")):
            assert recording.main([ADDRESS, "--captions"]) == 1
        assert "no English captions" in capsys.readouterr().out


class TestARecordingInsideANarratedVideo:
    """A scene plan is narrated by the app's voice, and the scenes that say
    ``"recording"`` play that part of a YouTube video instead."""

    def _plan(self, top=None, **scene_changes):
        import json

        scenes = [
            {"narration": "He was taken to the station.", "prompt": "a police station"},
            {"narration": "What did you use?", "prompt": "a kitchen drawer",
             "recording": "0:10-0:20"},
            {"narration": "A hammer.", "prompt": "a hammer on a table",
             "recording": "0:10-0:20"},
            {"narration": "He was charged that night.", "prompt": "a cell door"},
        ]
        for number, change in scene_changes.items():
            scenes[int(number[1:]) - 1].update(change)
        plan = {"subject": "An interview", "scenes": scenes}
        if top is not False:
            plan["recording"] = top or {"url": ADDRESS}
        return json.dumps(plan)

    def _parsed(self, *args, **kwargs):
        from app.services import scene_plan

        return scene_plan.parse(self._plan(*args, **kwargs))

    def test_a_scene_says_which_part_of_the_video_it_plays(self):
        from app.services import scene_plan

        plan = self._parsed()
        heard = {"url": ADDRESS, "parts": "0:10-0:20"}
        assert [scene["recording"] for scene in plan["scenes"]] == [None, heard, heard, None]
        assert scene_plan.recorded(plan["scenes"]) == [2, 3]
        kept = scene_plan.stored(plan)
        assert kept[1]["recording"] == heard and "recording" not in kept[0]
        # the script is still the whole thing, a line per sentence
        assert scene_plan.script_of(plan).split("\n") == [
            "He was taken to the station.", "What did you use?", "A hammer.",
            "He was charged that night."]

    def test_scenes_with_the_same_part_are_one_piece(self):
        from app.services import scene_plan

        pieces = scene_plan.pieces_of(self._parsed()["scenes"])
        assert [(bool(taken), len(scenes)) for taken, scenes in pieces] == [
            (False, 1), (True, 2), (False, 1)]

    def test_a_scene_may_name_its_own_video(self):
        plan = self._parsed(top=False, s2={"recording": {"url": ADDRESS, "parts": "0:10-0:20"}},
                            s3={"recording": {"url": ADDRESS, "parts": "0:10-0:20"}})
        assert plan["scenes"][1]["recording"]["url"] == ADDRESS

    def test_parts_at_the_top_lay_the_whole_plan_over_them(self):
        from app.services import scene_plan

        plan = self._parsed(top={"url": ADDRESS, "parts": "1:00-2:00"})
        assert scene_plan.recorded(plan["scenes"]) == [1, 2, 3, 4]
        assert {scene["recording"]["parts"] for scene in plan["scenes"]} == {"1:00-2:00"}

    @pytest.mark.parametrize("top, changes, said", [
        (False, {}, "scene 2: \"recording\" does not say which video"),
        (None, {"s2": {"recording": "soon"}}, "scene 2: .*not a part of the video"),
        (None, {"s2": {"recording": {"parts": "0:10-0:20", "voice": "x"}}}, "not 'voice'"),
        (None, {"s3": {"pause_after": 1}}, "scene 3 plays the recording"),
        (None, {"s1": {"narration": "He was taken to the station,"}},
         "scene 1 stops mid-sentence where the sound changes"),
        (None, {"s3": {"narration": "A hammer and"}},
         "scene 3 stops mid-sentence where the recording ends"),
    ])
    def test_what_cannot_be_played_is_refused(self, top, changes, said):
        from app.services import scene_plan

        with pytest.raises(scene_plan.ScenePlanError, match=said):
            self._parsed(top, **changes)

    def test_a_narrated_plan_has_no_recording(self):
        from app.services import scene_plan

        plan = self._parsed(top=False, s2={"recording": None}, s3={"recording": None})
        assert scene_plan.recorded(plan["scenes"]) == []
        assert not recording.mixed(scene_plan.stored(plan))

    def test_the_voice_reads_its_scenes_and_the_rest_is_fetched(self, tmp_path):
        from app.services import scene_plan

        said, joined = [], []

        def speak(text, file):
            said.append(text)
            Path(file).write_bytes(b"voice")
            return True

        def fetch(address, parts, folder):
            path = os.path.join(folder, "sound-x.mp3")
            Path(path).write_bytes(b"mp3")
            return path

        def join(files, target):
            joined.extend(os.path.basename(file) for file in files)
            Path(target).write_bytes(b"all")

        scenes = scene_plan.stored(self._parsed(s1={"pause_after": 1}))
        with patch.object(footage, "fetch_sound", side_effect=fetch) as fetched, \
                patch.object(recording, "_join", side_effect=join):
            recording.narrate_around(scenes, speak, str(tmp_path), str(tmp_path / "audio.mp3"))
        assert said == ["He was taken to the station. [pause: 1s]",
                        "He was charged that night."]
        assert fetched.call_args.args[:2] == (ADDRESS, "0:10-0:20")
        assert joined == ["narrated-1.mp3", "sound-x.mp3", "narrated-3.mp3"]
        assert sorted(os.listdir(tmp_path)) == ["audio.mp3", "sound-x.mp3"]

    def test_a_recording_that_cannot_be_fetched_is_said(self, tmp_path):
        from app.services import scene_plan

        scenes = scene_plan.stored(self._parsed())
        with patch.object(footage, "fetch_sound",
                          side_effect=footage.FootageError("YouTube would not")):
            with pytest.raises(recording.RecordingError, match="0:10-0:20.*YouTube would not"):
                recording.narrate_around(
                    scenes, lambda text, file: bool(Path(file).write_bytes(b"v")),
                    str(tmp_path), str(tmp_path / "audio.mp3"))

    def test_the_pieces_come_out_as_one_recording(self, tmp_path):
        ffmpeg = utils.get_ffmpeg_binary()
        files = []
        for number, seconds in enumerate((1.0, 2.0)):
            file = str(tmp_path / f"{number}.mp3")
            subprocess.run([ffmpeg, "-y", "-loglevel", "error", "-f", "lavfi", "-i",
                            f"sine=frequency=440:duration={seconds}", file], check=True)
            files.append(file)
        target = str(tmp_path / "audio.mp3")
        recording._join(files, target)
        from app.services import voice

        assert voice.get_audio_duration(target) == pytest.approx(3.3, abs=0.2)

    def _made(self, tmp_path, script=None):
        from app.services import scene_plan

        plan = self._parsed()
        params = SimpleNamespace(
            scene_plan=scene_plan.stored(plan), custom_audio_file=None,
            voice_name="chatterbox:default-Female", voice_rate=1.0)
        return params, script or scene_plan.script_of(plan)

    def test_the_audio_stage_makes_it(self, tmp_path):
        params, script = self._made(tmp_path)

        def around(scenes, speak, folder, target):
            Path(target).write_bytes(b"all")

        with patch.object(utils, "task_dir", return_value=str(tmp_path)), \
                patch.object(recording, "narrate_around", side_effect=around) as made, \
                patch.object(tm.voice, "get_audio_duration", return_value=41.2), \
                patch.object(tm.voice, "tts") as whole:
            audio, seconds, sub_maker = tm.generate_audio("t", params, script)
        assert audio == str(tmp_path / "audio.mp3") and seconds == 42
        assert sub_maker is None
        assert made.call_args.args[0] == params.scene_plan
        whole.assert_not_called()

    def test_a_script_that_left_the_plan_is_not_guessed_at(self, tmp_path):
        params, _ = self._made(tmp_path)
        with patch.object(utils, "task_dir", return_value=str(tmp_path)), \
                patch.object(recording, "narrate_around") as made, \
                patch.object(tm, "_mark_task_failed") as failed:
            got = tm.generate_audio("t", params, "Something else entirely.")
        assert got == (None, None, None)
        made.assert_not_called()
        assert "no longer matches the scene plan" in failed.call_args.args[2]

    def test_its_lines_are_timed_by_listening(self, tmp_path):
        params, script = self._made(tmp_path)
        params.subtitle_enabled = True
        with patch.object(utils, "task_dir", return_value=str(tmp_path)), \
                patch.dict(config.app, {"subtitle_provider": "edge"}), \
                patch.object(tm, "_time_script_against_recording",
                             return_value=True) as timed:
            got = tm.generate_subtitle("t", params, script, None, "audio.mp3")
        assert got == str(tmp_path / "subtitle.srt")
        timed.assert_called_once()

    def test_one_line_is_not_re_recorded_apart_from_them(self):
        from app.services import narration_retake, scene_manifest, scene_plan

        payload = {"params": {"scene_plan": scene_plan.stored(self._parsed())}}
        with patch.object(scene_manifest, "load_raw", return_value=payload):
            with pytest.raises(narration_retake.RetakeError, match="recordings taken from a video"):
                narration_retake._checked("t", 0, voiced=True)

    def test_the_form_left_on_use_my_recording_does_not_refuse_it(self):
        from app.services import scene_plan

        with patch.dict(config.ui, {"voice_mode": new_video.VOICE_UPLOAD,
                                    "voice_name": "en-US-GuyNeural-Male"}), \
                patch.dict(config.app, {"video_source": "openai_image"}):
            params = new_video.build_params({
                "scene_plan": self._plan(), "voice_mode": new_video.VOICE_UPLOAD,
                "video_source": "openai_image", "confirm_charge": True})
            assert scene_plan.recorded(params.scene_plan) == [2, 3]
            with pytest.raises(new_video.NewVideoError, match="upload your recording first"):
                new_video.build_params({
                    "scene_plan": self._plan(top=False, s2={"recording": None},
                                             s3={"recording": None}),
                    "voice_mode": new_video.VOICE_UPLOAD,
                    "video_source": "openai_image", "confirm_charge": True})
