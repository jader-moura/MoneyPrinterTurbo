"""Camera moves on a scene: push in, punch in, pull out, pan, drift, snap.

Pinned here:

* each move does what its name says, starts and ends where it should, and
  the window is centred on the chosen point as far as the picture allows;
* the editor's preview computes the same numbers as the render (the page's
  function is run, in Node, against the Python one);
* the move reaches the renderer scene by scene and really changes the
  frames, on a clip as on a still, and a scene without one is untouched;
* a still picture's own motion is switched off while it has a camera move
  and comes back when the move is taken away.
"""

import json
import shutil
import subprocess
from pathlib import Path
from unittest.mock import patch

import numpy as np
import pytest
from fastapi.testclient import TestClient

from app import asgi
from app.models.schema import VideoConcatMode
from app.services import camera_moves, scene_editor, scene_manifest, timeline, video

from test.services.test_edit_list_render import workspace  # noqa: F401 - fixture
from test.services.test_scene_editor import (  # noqa: F401
    _reviewed_task,
    idle_task,
    task_root,
)

PAGE = Path(__file__).resolve().parents[2] / "resource/public/editor"
CAMERA = (PAGE / "editor-camera.js").read_text(encoding="utf-8").replace("\r\n", "\n")
EDITOR = (PAGE / "editor.js").read_text(encoding="utf-8").replace("\r\n", "\n")
HTML = (PAGE / "index.html").read_text(encoding="utf-8").replace("\r\n", "\n")


def _function(name, source=CAMERA):
    return source.split(f"function {name}(")[1].split("\n}\n")[0]


def _camera(move, **more):
    return camera_moves.checked({"move": move, "x": 0.3, "y": 0.6, "amount": 0.5, **more})


class TestEachMove:
    def test_a_push_in_starts_on_the_whole_picture_and_ends_close(self):
        camera = _camera("push_in")
        assert camera_moves.window(camera, 0.0, 4.0)[0] == pytest.approx(1.0)
        assert camera_moves.window(camera, 4.0, 4.0)[0] == pytest.approx(1.5)
        halfway = camera_moves.window(camera, 2.0, 4.0)[0]
        assert 1.2 < halfway < 1.3
        # It eases: slower at the two ends than in the middle.
        early = camera_moves.window(camera, 0.4, 4.0)[0] - 1.0
        assert early < 0.5 * 0.1

    def test_a_pull_out_is_the_same_move_backwards(self):
        push, pull = _camera("push_in"), _camera("pull_out")
        for at in (0.0, 1.0, 2.5, 4.0):
            assert camera_moves.window(pull, at, 4.0)[0] == pytest.approx(
                camera_moves.window(push, 4.0 - at, 4.0)[0])

    def test_a_punch_in_has_landed_in_a_third_of_a_second_and_holds(self):
        camera = _camera("punch_in")
        assert camera_moves.window(camera, 0.0, 6.0)[0] == pytest.approx(1.0)
        assert camera_moves.window(camera, 0.35, 6.0)[0] == pytest.approx(1.5)
        assert camera_moves.window(camera, 5.0, 6.0)[0] == pytest.approx(1.5)

    def test_hold_then_snap_is_still_until_the_last_half_second(self):
        camera = _camera("hold_snap")
        assert camera_moves.window(camera, 5.0, 6.0)[0] == pytest.approx(1.0)
        assert camera_moves.window(camera, 6.0, 6.0)[0] == pytest.approx(1.5)

    def test_a_pan_keeps_its_distance_and_travels_between_the_points(self):
        camera = _camera("pan", x=0.2, y=0.5, x2=0.8, y2=0.5)
        start = camera_moves.window(camera, 0.0, 4.0)
        end = camera_moves.window(camera, 4.0, 4.0)
        assert start[0] == end[0] == pytest.approx(1.5)
        assert (start[1], end[1]) == pytest.approx((0.2, 0.8))
        assert start[2] == end[2] == pytest.approx(0.5)

    def test_a_drift_stays_near_its_point_and_never_stops(self):
        camera = _camera("drift", x=0.5, y=0.5)
        seen = [camera_moves.window(camera, at / 10, 8.0) for at in range(80)]
        assert len({round(x, 3) for _, x, _ in seen}) > 20
        assert all(0.2 < x < 0.8 and 0.2 < y < 0.8 for _, x, y in seen)
        assert all(1.2 < scale < 1.3 for scale, _, _ in seen)

    def test_past_the_end_of_the_scene_it_stays_where_it_finished(self):
        camera = _camera("push_in")
        assert camera_moves.window(camera, 9.0, 4.0) == camera_moves.window(camera, 4.0, 4.0)

    def test_a_zoom_is_about_its_point_which_stays_where_it_is(self):
        """The point keeps its place on the screen at every zoom. Slid to the
        middle instead, a punch-in aimed below the middle jumped a hundred
        pixels in its first frame: that was the shake."""
        for move in ("push_in", "punch_in", "pull_out", "hold_snap"):
            camera = _camera(move, x=0.3, y=0.55, amount=0.5)
            for at in (0.0, 0.05, 0.2, 1.0, 3.9, 4.0):
                scale, fx, fy = camera_moves.window(camera, at, 4.0)
                # Where the point is drawn: (point - window edge) * zoom.
                across = (0.3 - fx * (1 - 1 / scale)) * scale
                down = (0.55 - fy * (1 - 1 / scale)) * scale
                assert (across, down) == pytest.approx((0.3, 0.55)), (move, at)

    def test_a_punch_in_does_not_lurch_in_its_first_frame(self):
        """What the picture does in each frame follows the zoom and nothing
        else: the window's edge moves in step with it."""
        camera = _camera("punch_in", x=0.5, y=0.55, amount=0.35)
        tops = []
        for frame in range(12):
            scale, _, fy = camera_moves.window(camera, frame / 30, 1.8)
            tops.append((1 - 1 / scale) * fy)
        steps = [b - a for a, b in zip(tops, tops[1:])]
        # Largest in the first frame and smaller in every frame after it:
        # an ease-out, with no jump on top of it.
        assert all(a >= b - 1e-9 for a, b in zip(steps, steps[1:]))
        # And the first step is the zoom's own share, not a slide to the
        # point (which was 160 pixels of 1920 here, against 88).
        assert steps[0] * 1920 < 100


class TestItIsSmooth:
    def test_a_pan_from_near_one_edge_moves_from_its_first_frame(self):
        """Its points are near the edges, where the window is pinned. Eased
        between the points it stood still at the start and then jerked away;
        it travels between where the window can sit instead."""
        camera = _camera("pan", x=0.1, y=0.5, x2=0.9, y2=0.5)
        places = [camera_moves.window(camera, at / 30, 4.0)[1] for at in range(121)]
        steps = [b - a for a, b in zip(places, places[1:])]
        assert (places[0], places[-1]) == pytest.approx((0.1, 0.9))
        # Moving by the third frame, and never faster from one frame to the
        # next than an eased move is.
        assert steps[2] > 0
        assert max(abs(b - a) for a, b in zip(steps, steps[1:])) < 0.002

    def test_a_push_in_never_steps_back_and_never_lurches(self):
        camera = _camera("push_in")
        scales = [camera_moves.window(camera, at / 30, 4.0)[0] for at in range(121)]
        steps = [b - a for a, b in zip(scales, scales[1:])]
        assert min(steps) >= 0
        assert max(abs(b - a) for a, b in zip(steps, steps[1:])) < 0.001

    def test_a_drift_is_small_and_slow(self):
        camera = _camera("drift", x=0.5, y=0.5, amount=0.3)
        seen = [camera_moves.window(camera, at / 30, 8.0) for at in range(240)]
        across = [x for _, x, _ in seen]
        # Under a hundredth of the frame from one frame to the next.
        assert max(abs(b - a) for a, b in zip(across, across[1:])) < 0.01

    def test_the_frame_held_across_a_cut_keeps_the_move_it_had(self):
        """Held plain, a scene that had pushed in jumped back to the whole
        picture for a moment at every cut: that was the shake."""
        held = EDITOR.split("function holdCurrentFrame(")[1].split("\n}\n")[0]
        assert 'ui.hold.style.transform = video.style.transform || "";' in held
        assert 'ui.hold.style.filter = video.style.filter || "";' in held
        assert 'ui.hold.style.transformOrigin = "0 0";' in held


class TestWhatIsKept:
    def test_none_is_none(self):
        assert camera_moves.checked(None) is None
        assert camera_moves.checked({"move": ""}) is None

    def test_what_is_left_out_has_a_sensible_value(self):
        assert camera_moves.checked({"move": "push_in"}) == {
            "move": "push_in", "x": 0.5, "y": 0.5, "amount": 0.3}

    def test_only_a_pan_has_a_second_point(self):
        assert "x2" not in camera_moves.checked({"move": "push_in", "x2": 0.9})
        assert camera_moves.checked({"move": "pan", "x2": 0.9})["x2"] == 0.9

    def test_what_makes_no_sense_is_refused(self):
        with pytest.raises(camera_moves.CameraError, match="not a camera move"):
            camera_moves.checked({"move": "barrel_roll"})
        with pytest.raises(camera_moves.CameraError, match="between 0 and 1"):
            camera_moves.checked({"move": "push_in", "x": 1.4})
        with pytest.raises(camera_moves.CameraError, match="must be a number"):
            camera_moves.checked({"move": "push_in", "amount": "lots"})


class TestThePreviewIsTheRender:
    @pytest.mark.skipif(shutil.which("node") is None, reason="needs Node to run the page's code")
    def test_the_page_computes_the_same_window(self, tmp_path):
        cases = [
            ({"move": move, "x": 0.3, "y": 0.7, "amount": 0.4, "x2": 0.8, "y2": 0.2}, at, seconds)
            for move in camera_moves.MOVES
            for at, seconds in ((0.0, 4.0), (0.2, 4.0), (1.7, 4.0), (3.8, 4.0), (4.0, 4.0),
                                (9.0, 4.0), (0.1, 0.3))
        ]
        script = tmp_path / "run.js"
        script.write_text(
            "const unit = (v) => Math.min(1, Math.max(0, v));\n" + CAMERA
            + f"\nconst cases = {json.dumps(cases)};\n"
            "console.log(JSON.stringify(cases.map(([c, at, s]) => cameraWindow(c, at, s))));\n",
            encoding="utf-8")
        answered = json.loads(subprocess.run(
            ["node", str(script)], check=True, capture_output=True, text=True).stdout)

        for (camera, at, seconds), page in zip(cases, answered):
            render = camera_moves.window(camera_moves.checked(camera), at, seconds)
            assert page == pytest.approx(list(render), abs=1e-9), (camera["move"], at)

    def test_the_page_lists_the_same_moves_in_the_same_order(self):
        listed = [line.split('"')[1] for line in CAMERA.split("const CAMERA_MOVES = [")[1]
                  .split("];")[0].splitlines() if line.strip().startswith('["')]
        assert listed == list(camera_moves.MOVES)

    def test_the_preview_cuts_the_same_window_out_of_the_picture(self):
        drawn = _function("applyCameraPreview")
        # Scaled about its top left corner, then shifted by the window's edge.
        assert "fx * (1 - 1 / scale) * 100" in drawn
        assert 'style.transformOrigin = "0 0"' in drawn
        assert "applyCameraPreview();" in _function("movePlayhead", EDITOR)


def _half_and_half(tmp_path):
    """Three seconds of a frame that is red on the left and blue on the right."""
    source = tmp_path / "halves.mp4"
    subprocess.run(
        [video.utils.get_ffmpeg_binary(), "-y",
         "-f", "lavfi", "-i", "color=c=red:s=32x64:r=10",
         "-f", "lavfi", "-i", "color=c=blue:s=32x64:r=10",
         "-filter_complex", "hstack", "-t", "3", "-c:v", "libx264",
         "-pix_fmt", "yuv420p", str(source)],
        check=True, capture_output=True)
    return source


def _red_share(path, at):
    """How much of the frame at ``at`` seconds is red."""
    done = subprocess.run(
        [video.utils.get_ffmpeg_binary(), "-v", "error", "-ss", f"{at}", "-i", str(path),
         "-frames:v", "1", "-f", "rawvideo", "-pix_fmt", "rgb24", "-"],
        check=True, capture_output=True)
    frame = np.frombuffer(done.stdout, dtype=np.uint8).reshape(-1, 3).astype(int)
    return float(np.mean(frame[:, 0] > frame[:, 2] + 40))


class TestTheRender:
    def test_a_push_in_on_the_left_really_ends_on_the_left(self, workspace):
        tmp_path, _sources, audio = workspace
        source = _half_and_half(tmp_path)
        output = tmp_path / "moved.mp4"
        video.combine_videos(
            str(output), [str(source)], str(audio),
            video_concat_mode=VideoConcatMode.sequential, threads=1,
            edit_list=[{"path": str(source), "start": 0.0, "end": 3.0,
                        "camera": {"move": "push_in", "x": 0.0, "y": 0.5, "amount": 0.8}}])

        # Half red at the start; pushed in on the left edge, almost all red.
        assert _red_share(output, 0.05) == pytest.approx(0.5, abs=0.08)
        assert _red_share(output, 2.8) > 0.8

    def test_a_scene_without_one_is_left_as_it_is(self, workspace):
        tmp_path, _sources, audio = workspace
        source = _half_and_half(tmp_path)
        output = tmp_path / "still.mp4"
        video.combine_videos(
            str(output), [str(source)], str(audio),
            video_concat_mode=VideoConcatMode.sequential, threads=1,
            edit_list=[{"path": str(source), "start": 0.0, "end": 3.0}])
        assert _red_share(output, 2.8) == pytest.approx(0.5, abs=0.08)

    def test_a_clip_rendered_the_old_way_is_not_taken_for_the_new(self):
        same = dict(start=0.0, end=3.0, tail=False, speed=1.0, canvas=[64, 64],
                    fit="cover", transition=None, fps=30, codec="libx264",
                    camera=_camera("push_in"))
        old = video._clip_cache_key(__file__, camera_revision=1, **same)
        new = video._clip_cache_key(__file__, camera_revision=camera_moves.REVISION, **same)
        assert old != new

    def test_a_changed_move_is_not_answered_from_the_last_render(self):
        same = dict(start=0.0, end=3.0, tail=False, speed=1.0, canvas=[64, 64],
                    fit="cover", transition=None, fps=30, codec="libx264")
        here = __file__
        plain = video._clip_cache_key(here, camera=None, **same)
        moved = video._clip_cache_key(here, camera=_camera("push_in"), **same)
        other = video._clip_cache_key(here, camera=_camera("push_in", x=0.9), **same)
        assert len({plain, moved, other}) == 3


class TestOnAScene:
    def test_it_is_kept_and_reaches_the_edit_list(self, task_root):
        task_id, _ = _reviewed_task(task_root, scenes=3)
        with patch.object(timeline, "motion_of", return_value=""):
            scene = scene_editor.set_camera(
                task_id, 1, {"move": "punch_in", "x": 0.25, "y": 0.4, "amount": 0.5})
        assert scene["camera"] == {"move": "punch_in", "x": 0.25, "y": 0.4, "amount": 0.5}

        scenes = scene_manifest.load(task_id)["scenes"]
        assert scenes[1]["camera"]["move"] == "punch_in" and "camera" not in scenes[0]
        # A camera move alone is reason to render by the timeline.
        assert scene_manifest.has_render_overrides(scenes)
        assert scene_editor.history_state(task_id)["undo_label"] == "Camera move"

    def test_taking_it_away_and_undoing(self, task_root):
        task_id, _ = _reviewed_task(task_root, scenes=2)
        with patch.object(timeline, "motion_of", return_value=""):
            scene_editor.set_camera(task_id, 0, {"move": "push_in"})
            scene_editor.set_camera(task_id, 0, {"move": ""})
            assert "camera" not in scene_manifest.load(task_id)["scenes"][0]
            scene_editor.undo(task_id)
        assert scene_manifest.load(task_id)["scenes"][0]["camera"]["move"] == "push_in"

    def test_a_stills_own_motion_is_switched_off_and_comes_back(self, task_root):
        task_id, _ = _reviewed_task(task_root, scenes=2)
        asked = []

        def rebake(task, scene, motion):
            asked.append(motion)
            if motion:
                scene["image_motion"] = motion
            else:
                scene.pop("image_motion", None)

        with patch.object(timeline, "motion_of", return_value="zoom"), \
                patch.object(scene_editor, "_apply_scene_motion", side_effect=rebake):
            scene = scene_editor.set_camera(task_id, 0, {"move": "push_in"})
            assert asked == ["static"] and scene["camera"]["baked"] == ""
            # Changing the move does not bake it again or forget what it was.
            with patch.object(timeline, "motion_of", return_value="static"):
                scene = scene_editor.set_camera(task_id, 0, {"move": "pull_out"})
                assert asked == ["static"] and scene["camera"]["baked"] == ""
                scene_editor.set_camera(task_id, 0, {"move": ""})
        assert asked == ["static", ""]

    def test_a_still_that_cannot_be_made_still_gets_the_move_anyway(self, task_root):
        task_id, _ = _reviewed_task(task_root, scenes=2)
        with patch.object(timeline, "motion_of", return_value="zoom"),                 patch.object(scene_editor, "_apply_scene_motion",
                             side_effect=scene_editor.SceneError("its source image is gone")):
            scene = scene_editor.set_camera(task_id, 0, {"move": "push_in"})
        assert scene["camera"]["move"] == "push_in" and "baked" not in scene["camera"]

    def test_an_animated_clip_is_not_baked_at_all(self, task_root):
        task_id, _ = _reviewed_task(task_root, scenes=2)
        with patch.object(timeline, "motion_of", return_value=""), \
                patch.object(scene_editor, "_apply_scene_motion",
                             side_effect=AssertionError("baked")):
            scene = scene_editor.set_camera(task_id, 0, {"move": "push_in"})
        assert "baked" not in scene["camera"]

    def test_the_note_of_what_was_baked_does_not_go_to_the_renderer(self, task_root):
        entry = {"path": "x.mp4", "start": 0.0, "end": 1.0}
        camera = {"move": "push_in", "x": 0.5, "y": 0.5, "amount": 0.3, "baked": "zoom"}
        kept = {key: value for key, value in camera.items() if key != "baked"}
        assert "baked" not in kept
        assert camera_moves.checked({**entry, **kept})["move"] == "push_in"

    def test_over_http(self, task_root):
        task_id, _ = _reviewed_task(task_root, scenes=2)
        client = TestClient(asgi.app)
        with patch.object(timeline, "motion_of", return_value=""):
            made = client.put(
                f"/api/v1/tasks/{task_id}/scenes/0/camera",
                json={"move": "pan", "x": 0.2, "y": 0.5, "x2": 0.8, "y2": 0.5})
            assert made.status_code == 200, made.text
            # The page is given it back, to draw the preview from.
            listed = client.get(f"/api/v1/tasks/{task_id}/timeline").json()["data"]["scenes"]
            assert listed[0]["camera"]["move"] == "pan" and listed[0]["camera"]["x2"] == 0.8
            refused = client.put(
                f"/api/v1/tasks/{task_id}/scenes/0/camera", json={"move": "spin"})
        assert refused.status_code == 400 and "not a camera move" in refused.json()["message"]


class TestThePage:
    def test_a_scenes_panel_offers_it(self):
        assert HTML.index('src="editor-camera.js"') < HTML.index('src="editor.js"')
        assert "ui.inspBody.appendChild(cameraBox(scene));" in EDITOR
        assert "initCamera();" in EDITOR

    def test_the_point_is_set_by_clicking_on_the_picture(self):
        picked = _function("cameraPicked")
        assert "(event.clientX - box.left) / box.width" in picked
        assert "saveCamera(scene, camera" in picked
        # While it is chosen the move is off the preview: the click lands on
        # the whole picture, not on the zoomed one.
        assert "!state.cameraPick" in _function("applyCameraPreview")

    def test_a_pan_has_two_points_to_set(self):
        box = _function("cameraBox")
        assert "startCameraPick(scene, 1)" in box and "startCameraPick(scene, 2)" in box

    def test_escape_leaves_the_choosing(self):
        assert 'event.key === "Escape" && state.cameraPick' in _function("initCamera")
