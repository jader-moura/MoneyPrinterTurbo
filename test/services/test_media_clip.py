"""A video of the user's own can be put between two scenes: uploaded, it is
a clip of its own on the timeline, with its own picture and sound.

Pinned here:

* the file is kept in the task's own folder, under a name safe to put in a
  path, and a file that is not a video is refused; there is no library;
* it is added at a cut, moved to another, undone, and left at its cut when
  the scene next to it is deleted; a copy of a scene does not play it again;
* a scene plan writes it by the path of the file;
* it is put into the finished file at that cut: the video is longer by the
  clip, the clip's own picture is on screen there, and what came after still
  comes after;
* the editor has "+ Video", which uploads a file, and draws the clip as a
  block of its own; the skill says how a plan writes it.
"""

import json
import os
import subprocess
from pathlib import Path
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

from app import asgi
from app.services import direction_preview, media_clip, scene_editor, scene_manifest, scene_plan
from app.services import video as video_service
from app.utils import utils

from test.services.test_direction_preview import (  # noqa: F401 - fixtures
    LINES,
    _from_the_subtitles,
    _task,
    forgotten,
    task_root,
)

ROOT = Path(__file__).resolve().parents[2]
PAGE = ROOT / "resource/public/editor"
SKILL = (ROOT / ".claude/skills/scene-plan/SKILL.md").read_text(encoding="utf-8")
ON_FIRST = {"file": "intro.mp4", "at": "before"}


def _clip(path, colour, seconds, *, sound=True, size="320x180"):
    """A plain colour with a tone under it."""
    arguments = [utils.get_ffmpeg_binary(), "-y", "-v", "error",
                 "-f", "lavfi", "-i", f"color=c={colour}:s={size}:r=30:d={seconds}"]
    if sound:
        arguments += ["-f", "lavfi", "-i", f"sine=frequency=440:duration={seconds}"]
    arguments += ["-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p",
                  "-shortest", str(path)]
    subprocess.run(arguments, check=True)
    return str(path)


def _colour_at(path, seconds):
    """(r, g, b) of the middle of the frame at ``seconds``."""
    raw = subprocess.run(
        [utils.get_ffmpeg_binary(), "-v", "error", "-ss", f"{seconds}", "-i", str(path),
         "-frames:v", "1", "-vf", "scale=1:1", "-f", "rawvideo", "-pix_fmt", "rgb24", "-"],
        capture_output=True, check=True).stdout
    return tuple(raw[:3])


@pytest.fixture
def intro(tmp_path):
    """A two-second blue video with a tone, somewhere on this machine."""
    return _clip(tmp_path / "intro.mp4", "blue", 2)


def _reviewed(task_root, scenes=3):
    from test.services.test_scene_editor import _reviewed_task
    return _reviewed_task(task_root, scenes=scenes)[0]


def _kept(task_id):
    return [scene.get("media") for scene in scene_manifest.load(task_id)["scenes"]]


@pytest.fixture
def idle():
    with patch("app.services.scene_editor._require_idle"):
        yield


class TestTheFile:
    def test_it_is_kept_in_the_tasks_folder_under_a_safe_name(self, task_root, tmp_path):
        task_id = _reviewed(task_root)
        source = _clip(tmp_path / "Vinheta do canal… (final).mp4", "blue", 1)
        name = media_clip.keep(task_id, source)
        assert name == "Vinheta-do-canal-final.mp4"
        assert os.path.isfile(os.path.join(utils.task_dir(task_id), "media", name))
        # The same file again is the same file.
        assert media_clip.keep(task_id, source) == name

    def test_what_is_not_a_video_is_refused(self, task_root, tmp_path):
        task_id = _reviewed(task_root)
        text = tmp_path / "notes.mp4"
        text.write_text("not a video")
        with pytest.raises(media_clip.MediaClipError, match="not a video"):
            media_clip.keep(task_id, str(text))
        song = tmp_path / "song.mp3"
        song.write_bytes(b"a song")
        with pytest.raises(media_clip.MediaClipError, match="video file"):
            media_clip.keep(task_id, str(song))
        with patch.object(media_clip, "LONGEST_SECONDS", 0.5):
            with pytest.raises(media_clip.MediaClipError, match="at most"):
                media_clip.keep(task_id, _clip(tmp_path / "long.mp4", "red", 1))

    def test_only_a_name_of_the_tasks_folder_is_a_path(self, task_root, intro):
        task_id = _reviewed(task_root)
        name = media_clip.keep(task_id, intro)
        assert media_clip.path_of(task_id, name).endswith(name)
        for wrong in ("../script.json", "C:/Windows/win.ini", "", "gone.mp4"):
            with pytest.raises(media_clip.MediaClipError):
                media_clip.path_of(task_id, wrong)

    def test_what_a_plan_or_a_request_may_write(self, intro, tmp_path):
        assert media_clip.checked(intro) == {"file": os.path.abspath(intro), "at": "before"}
        assert media_clip.checked(f"{intro}@after")["at"] == "after"
        assert media_clip.checked({"file": intro, "at": "end"})["at"] == "after"
        assert media_clip.checked(None) is None and media_clip.checked({"file": ""}) is None
        with pytest.raises(media_clip.MediaClipError, match="there is no file at"):
            media_clip.checked(str(tmp_path / "nothing.mp4"))
        with pytest.raises(media_clip.MediaClipError, match='"before" its scene or "after"'):
            media_clip.checked({"file": intro, "at": "middle"})


class TestOnTheTimeline:
    def test_it_is_added_at_a_cut_moved_and_undone(self, task_root, intro, idle):
        task_id = _reviewed(task_root)
        media_clip.place(task_id, intro, 0)
        assert _kept(task_id) == [ON_FIRST, None, None]
        assert media_clip.listed(task_id) == [{"file": "intro.mp4", "seconds": 2.0}]
        # To the end of the video: one step, and the clip is in one place only.
        media_clip.place(task_id, "", 3, source=0)
        assert _kept(task_id) == [None, None, {"file": "intro.mp4", "at": "after"}]
        media_clip.place(task_id, "", 1, source=2)
        assert _kept(task_id) == [None, ON_FIRST, None]
        assert scene_editor.history_state(task_id)["undo"] == 3
        scene_editor.undo(task_id)
        assert _kept(task_id) == [None, None, {"file": "intro.mp4", "at": "after"}]
        with pytest.raises(media_clip.MediaClipError, match="no clip there to move"):
            media_clip.place(task_id, "", 0, source=0)

    def test_two_clips_can_share_a_cut_and_a_third_is_refused(self, task_root, intro, idle):
        task_id = _reviewed(task_root)
        media_clip.place(task_id, intro, 1)
        media_clip.place(task_id, intro, 1)
        assert [one and one["at"] for one in _kept(task_id)] == ["after", "before", None]
        with pytest.raises(media_clip.MediaClipError, match="already a clip at that cut"):
            media_clip.place(task_id, intro, 1)

    def test_it_is_taken_off(self, task_root, intro, idle):
        task_id = _reviewed(task_root)
        media_clip.place(task_id, intro, 1)
        media_clip.put(task_id, 1, None)
        assert _kept(task_id) == [None, None, None]

    def test_deleting_the_scene_next_to_it_leaves_the_clip_at_its_cut(
            self, task_root, intro, idle):
        task_id = _reviewed(task_root)
        # Between scenes 1 and 2, kept on scene 2, which is deleted.
        media_clip.place(task_id, intro, 1)
        scene_editor.delete_scene(task_id, 1)
        assert _kept(task_id) == [None, ON_FIRST]
        # At the end of the video, and the last scene is deleted.
        media_clip.place(task_id, "", 2, source=1)
        scene_editor.delete_scenes(task_id, [scene_manifest.load(task_id)["scenes"][1]["id"]])
        assert _kept(task_id) == [{"file": "intro.mp4", "at": "after"}]

    def test_a_copy_of_the_scene_does_not_play_it_again(self, task_root, intro, idle):
        task_id = _reviewed(task_root)
        media_clip.place(task_id, intro, 1)
        scenes = scene_editor.duplicate_scene(task_id, 1)
        assert ["media" in scene for scene in scenes] == [False, True, False, False]

    def test_a_render_is_refused_while_its_file_is_missing(self, task_root, intro, idle):
        task_id = _reviewed(task_root)
        media_clip.place(task_id, intro, 0)
        os.remove(media_clip.path_of(task_id, "intro.mp4"))
        with pytest.raises(scene_editor.SceneError, match="not in this task's folder any more"):
            scene_editor.prepare_render(task_id)

    def test_where_each_one_cuts_into_the_video(self, task_root, intro, idle):
        task_id = _reviewed(task_root)
        windows = [{"start": 0.0, "end": 4.0}, {"start": 4.0, "end": 9.0},
                   {"start": 9.0, "end": 12.0}]
        with patch.object(scene_editor, "planned_windows", return_value=windows):
            media_clip.place(task_id, intro, 1)
            assert [at for at, _ in media_clip.cuts(task_id)] == [4.0]
            media_clip.place(task_id, "", 2, source=1)
            assert [at for at, _ in media_clip.cuts(task_id)] == [9.0]
            # The first frame and the last: wherever the render put them.
            media_clip.place(task_id, "", 1, source=2)
            media_clip.place(task_id, intro, 0)
            media_clip.place(task_id, intro, 3)
            assert [at for at, _ in media_clip.cuts(task_id)] == [0.0, 4.0, float("inf")]


class TestInTheScenePlan:
    @pytest.fixture(autouse=True)
    def timed_from_the_subtitles(self):
        with _from_the_subtitles():
            yield

    def _plan(self, *directions):
        scenes = [{"narration": line, "prompt": "a picture", **(extra or {})}
                  for line, extra in zip(LINES, list(directions) + [None] * len(LINES))]
        return scene_plan.parse(json.dumps({"subject": "x", "scenes": scenes}))

    def test_a_scene_gives_the_path_of_the_file(self, intro):
        plan = self._plan(None, None, {"media": intro}, {"media": {"file": intro, "at": "after"}})
        full = os.path.abspath(intro)
        assert plan["scenes"][2]["direction"]["media"] == {"file": full, "at": "before"}
        assert plan["scenes"][3]["direction"]["media"] == {"file": full, "at": "after"}
        report = scene_plan.report(plan)
        assert "media clip intro.mp4 before scene 3" in report
        assert "media clip intro.mp4 after scene 4" in report
        assert "MEDIA CLIP" in scene_plan.catalogue()

    def test_a_file_that_is_not_there_is_refused_by_scene_number(self, tmp_path):
        with pytest.raises(scene_plan.ScenePlanError, match="scene 2: there is no file at"):
            self._plan(None, {"media": str(tmp_path / "jingle.mp4")})

    def test_it_is_put_on_when_the_video_is_made(self, task_root, intro):
        task_id = _reviewed(task_root)
        planned = [{"narration": "a"}, {"narration": "b"},
                   {"narration": "c", "direction": {"media": media_clip.checked(intro)}},
                   ]
        assert media_clip.place_planned(task_id, planned) == 1
        assert _kept(task_id) == [None, None, ON_FIRST]
        # The program's doing: nothing for the user to undo.
        assert scene_editor.history_state(task_id)["undo"] == 0
        # One whose file is gone is left out; the video is still made.
        planned[0]["direction"] = {"media": {"file": "C:/nowhere/x.mp4", "at": "before"}}
        assert media_clip.place_planned(task_id, planned) == 1

    def test_a_direction_file_puts_it_on_a_video_that_exists(self, task_root, intro, idle):
        task_id = _task(task_root, directions=None)
        # One scene for each line of the plan, saying that line.
        (first,) = scene_manifest.load(task_id)["scenes"]
        scene_manifest.save_scenes(task_id, [
            {**first, "id": scene_manifest.new_scene_id(), "narration": line}
            for line in LINES])
        said = direction_preview.redirect(
            task_id, json.dumps({"scenes": {"3": {"media": intro}}}))
        assert "the clip intro.mp4 now plays before scene 3" in said
        assert scene_manifest.load(task_id)["scenes"][2]["media"] == ON_FIRST
        said = direction_preview.redirect(task_id, json.dumps({"scenes": {}}))
        assert "no media clip plays at scene 3 any more" in said
        assert "media" not in scene_manifest.load(task_id)["scenes"][2]


class TestInTheFinishedVideo:
    @pytest.fixture(autouse=True)
    def plain_encoder(self):
        with patch.object(video_service, "_get_effective_video_codec", return_value="libx264"):
            yield

    def test_it_plays_at_the_cut_and_the_video_carries_on(self, intro, tmp_path):
        # Three seconds of red, then three of green.
        red = _clip(tmp_path / "red.mp4", "red", 3)
        green = _clip(tmp_path / "green.mp4", "green", 3)
        video = tmp_path / "final-1.mp4"
        subprocess.run(
            [utils.get_ffmpeg_binary(), "-y", "-v", "error", "-i", red, "-i", green,
             "-filter_complex", "[0:v][0:a][1:v][1:a]concat=n=2:v=1:a=1[v][a]",
             "-map", "[v]", "-map", "[a]", "-preset", "ultrafast", str(video)], check=True)

        # Planned a little off the cut the renderer made: it goes on the cut.
        added = media_clip.insert(str(video), [(3.2, intro)], made_cuts=[3.0])

        assert added == pytest.approx(2.0, abs=0.1)
        about = media_clip._probe(str(video))
        assert about["seconds"] == pytest.approx(8.0, abs=0.15)
        assert (about["width"], about["height"], about["audio"]) == (320, 180, True)

        def which(seconds):
            r, g, b = _colour_at(video, seconds)
            return "red" if r > 150 else "blue" if b > 150 else "green" if g > 80 else "?"

        assert [which(at) for at in (1.5, 2.8, 3.2, 4.8, 5.2, 7.5)] == [
            "red", "red", "blue", "blue", "green", "green"]
        assert not list(tmp_path.glob("*.media.mp4"))

    def test_it_can_open_the_video_and_close_it(self, intro, tmp_path):
        video = _clip(tmp_path / "final-1.mp4", "red", 3)
        media_clip.insert(video, [(0.0, intro), (float("inf"), intro)])
        assert media_clip._probe(video)["seconds"] == pytest.approx(7.0, abs=0.15)
        assert _colour_at(video, 0.5)[2] > 150 and _colour_at(video, 3.0)[0] > 150
        assert _colour_at(video, 6.0)[2] > 150

    def test_a_silent_clip_and_another_shape_are_fitted_to_the_video(self, tmp_path):
        tall = _clip(tmp_path / "tall.mp4", "blue", 1, sound=False, size="180x320")
        video = _clip(tmp_path / "final-1.mp4", "red", 2)
        media_clip.insert(video, [(1.0, tall)])
        about = media_clip._probe(video)
        assert (about["width"], about["height"], about["audio"]) == (320, 180, True)
        assert about["seconds"] == pytest.approx(3.0, abs=0.15)
        # Its picture is in the middle of the frame, with black beside it.
        assert _colour_at(video, 1.5)[2] > 40

    def test_a_video_without_one_is_left_alone(self, task_root, tmp_path):
        task_id = _reviewed(task_root)
        video = tmp_path / "final-1.mp4"
        video.write_bytes(b"as it was")
        assert media_clip.insert_for_task(task_id, str(video)) == 0.0
        assert video.read_bytes() == b"as it was"


class TestTheEditor:
    @pytest.fixture
    def client(self):
        return TestClient(asgi.app)

    def test_a_video_is_uploaded_onto_the_timeline_moved_and_removed(
            self, client, task_root, intro):
        task_id = _reviewed(task_root)
        address = f"/api/v1/tasks/{task_id}/media"
        with open(intro, "rb") as handle:
            response = client.post(
                address, files={"file": ("intro.mp4", handle)}, data={"slot": "1"})
        assert response.status_code == 200, response.text
        assert response.json()["data"] == {
            "file": "intro.mp4", "media": [{"file": "intro.mp4", "seconds": 2.0}]}
        assert _kept(task_id) == [None, ON_FIRST, None]
        assert client.get(address).json()["data"]["media"][0]["file"] == "intro.mp4"
        assert client.get(f"{address}/intro.mp4").status_code == 200
        assert client.get(f"{address}/nothing.mp4").status_code == 404

        response = client.post(f"{address}/place", json={"slot": 0, "source": 1})
        assert response.status_code == 200, response.text
        assert _kept(task_id) == [ON_FIRST, None, None]
        # A path is not a name of the task's folder: nothing on disk is reached.
        assert client.post(
            f"{address}/place", json={"file": "../script.json", "slot": 2}).status_code == 400

        scene = f"/api/v1/tasks/{task_id}/scenes/0/media"
        assert client.put(scene, json={"file": "../../config.toml"}).status_code == 400
        assert client.put(scene, json={"file": ""}).status_code == 200
        assert _kept(task_id) == [None, None, None]

    def test_what_is_not_a_video_is_not_put_on(self, client, task_root):
        task_id = _reviewed(task_root)
        response = client.post(
            f"/api/v1/tasks/{task_id}/media", files={"file": ("x.mp4", b"no")}, data={"slot": "0"})
        assert response.status_code == 400
        assert _kept(task_id) == [None, None, None]

    def test_the_page_uploads_a_video_and_draws_it_as_a_clip_of_its_own(self):
        html = (PAGE / "index.html").read_text(encoding="utf-8")
        page = (PAGE / "editor.js").read_text(encoding="utf-8")
        own = (PAGE / "editor-media.js").read_text(encoding="utf-8")
        css = (PAGE / "editor.css").read_text(encoding="utf-8")
        assert html.index('src="editor-media.js"') < html.index('src="editor.js"')
        assert 'id="add-media"' in html and ">+ Video</button>" in html
        # The button is a file picker, and a file dropped on the track is taken.
        assert 'pickFile("video/*", (chosen) => uploadMedia(chosen, slot));' in own
        assert 'track.addEventListener("drop"' in own
        # A block on the pictures' track, not a setting of a scene.
        assert "drawMediaClips();" in page
        assert "if (!scene && drawMediaPanel()) return;" in page
        assert "!deleteSelectedMedia()" in page
        # Everything after it is drawn further along, on every track.
        assert 'clip.style.left = tx(offsets[index]) + "px";' in page
        assert 'bar.style.left = tx(segment.start) + "px";' in page
        assert "ui.playhead.style.left = playheadX()" in page
        for name in ("editor-direction.js", "editor-wave.js", "editor-snap.js"):
            assert "tx(" in (PAGE / name).read_text(encoding="utf-8"), name
        # The preview stops at the cut for it, and playing on skips it.
        assert "if (mediaDue(was, state.playhead)) return;" in page
        assert page.index("closeMediaPlayer();") < page.index("state.playing = true;")
        assert ".media-player" in css and ".clip.media-clip" in css


class TestTheSkill:
    def test_it_says_how_a_plan_writes_one(self):
        assert "| `media` | a scene |" in SKILL
        assert "@after" in SKILL
        assert "`camera` and `media`" in SKILL
        assert "vinheta" not in SKILL.replace("vinheta (", "")
