"""Video scenes: marked one by one, made in one batch, nothing else beside it.

What these hold
---------------
A clip takes minutes and the whole graphics card, so the feature is built on
three promises: a scene that cannot become a clip is refused when it is
marked, not forty minutes into a batch; while a batch runs no scene can be
edited, on any task; and a clip that fails or a batch that is stopped loses
nothing - finished clips stay, the rest stay marked, and the picture a clip
replaced can be put back.

The worker here is a stand-in script. It speaks the real worker's protocol
(see ``local_services/wanvideo/worker.py``) and writes a few bytes where the
real one writes a clip, so the batch logic runs for real: a process is
started, its stdout is read, and stopping it ends that process.
"""

import os
import shutil
import sys
import textwrap
import time

import pytest

from app.services import scene_editor, scene_manifest, scene_regen_queue, scene_video

from test.services.test_image_style_pinning import (  # noqa: F401 - fixtures
    _reviewed_task,
    idle_task,
    task_root,
)

FAKE_WORKER = textwrap.dedent(
    """
    import json, os, sys, time

    def say(event, **fields):
        print(json.dumps({"event": event, **fields}), flush=True)

    job = json.load(open(sys.argv[1], encoding="utf-8"))
    gate = os.environ.get("FAKE_GATE", "")
    print("a line a library printed")
    say("loading", what="loading the video model")
    say("ready", seconds=0.1)
    for clip in job["clips"]:
        say("clip", id=clip["id"])
        if "CRASH" in clip["prompt"]:
            os._exit(3)
        if "HOLD" in clip["prompt"]:
            # Until the test opens the gate, or the app ends this process.
            while gate and not os.path.exists(gate):
                time.sleep(0.02)
        for n in range(4):
            say("step", id=clip["id"], n=n + 1, of=4)
        if "FAIL" in clip["prompt"]:
            say("clip_failed", id=clip["id"], error="OutOfMemoryError: no room")
            continue
        with open(clip["out"], "wb") as handle:
            handle.write(json.dumps({k: clip.get(k) for k in ("frames", "image", "prompt")}).encode())
        say("clip_done", id=clip["id"], file=clip["out"], seconds=0.1)
    say("done")
    """
)


def wait_until(predicate, timeout=20.0, what="condition"):
    deadline = time.time() + timeout
    while time.time() < deadline:
        value = predicate()
        if value:
            return value
        time.sleep(0.02)
    raise AssertionError(f"timed out after {timeout}s waiting for {what}")


@pytest.fixture
def studio(task_root, tmp_path, monkeypatch):
    """A reviewed two-scene task, and a machine that can make video scenes."""
    worker = tmp_path / "fake_worker.py"
    worker.write_text(FAKE_WORKER, encoding="utf-8")
    gate = tmp_path / "gate"
    monkeypatch.setenv("FAKE_GATE", str(gate))
    monkeypatch.setattr(scene_video, "WORKER", str(worker))
    monkeypatch.setattr(scene_video, "interpreter", lambda: sys.executable)
    monkeypatch.setattr(scene_video, "_log_path", lambda: str(tmp_path / "wanvideo.log"))
    freed = []
    monkeypatch.setattr(scene_video, "_free_the_card", lambda: freed.append(True))
    monkeypatch.setattr(scene_video.llm, "unload_ollama_model", lambda *a, **k: False)
    # Fitting is ffmpeg's job; here the drawn file is simply delivered.
    monkeypatch.setattr(
        scene_video, "_fit", lambda raw, target, needed, frames: shutil.copyfile(raw, target))
    scene_regen_queue._reset_for_tests()

    task_id, _ = _reviewed_task(task_root, "task-video")
    scenes = scene_manifest.load(task_id)["scenes"]
    for scene in scenes:
        scene["duration"] = 4.0
    scene_manifest.save_scenes(task_id, scenes)

    class Studio:
        pass

    made = Studio()
    made.task_id, made.gate, made.freed = task_id, gate, freed
    yield made
    gate.write_text("open")
    wait_until(lambda: not scene_video.running(), what="the batch to end")
    scene_video.dismiss()


def scenes_of(task_id):
    return scene_manifest.load(task_id)["scenes"]


def run_to_the_end(task_id):
    scene_video.start(task_id)
    wait_until(lambda: not scene_video.running(), what="the batch to end")
    return scene_video.snapshot()


def test_frames_follow_the_scene_and_stay_what_the_model_accepts():
    assert scene_video.frames_for(3.0) == 53
    assert scene_video.frames_for(0.3) == scene_video.MIN_FRAMES
    # Longer than one clip: the most the model draws, slowed afterwards.
    assert scene_video.frames_for(8.0) == scene_video.MAX_FRAMES
    assert all((scene_video.frames_for(s / 10) - 1) % 4 == 0 for s in range(1, 120))


def test_a_fitted_clip_is_never_shorter_than_its_scene(tmp_path):
    """Run through the real ffmpeg: the scene would be clamped to a short clip."""
    import subprocess

    from app.services import timeline
    from app.utils import utils

    for needed in (1.8, 4.0, 7.146, scene_video.max_scene_seconds()):
        frames = scene_video.frames_for(needed)
        raw, fitted = str(tmp_path / f"raw-{needed}.mp4"), str(tmp_path / f"fit-{needed}.mp4")
        subprocess.run(
            [utils.get_ffmpeg_binary(), "-v", "error", "-y", "-f", "lavfi", "-i",
             f"testsrc2=size=160x96:rate={scene_video.FPS}", "-frames:v", str(frames),
             "-pix_fmt", "yuv420p", raw], check=True)
        scene_video._fit(raw, fitted, needed, frames)
        assert timeline.probe_duration(fitted) >= needed, (needed, frames)


def test_a_marked_scene_becomes_a_clip_and_keeps_its_picture(studio):
    picture = scenes_of(studio.task_id)[0]["material"]
    scene_video.mark(studio.task_id, 0, "image")
    assert scenes_of(studio.task_id)[0]["animate"] == "image"

    result = run_to_the_end(studio.task_id)

    assert (result["state"], result["done"], result["failed"]) == ("done", 1, 0)
    assert studio.freed, "the image server was never asked to give up the card"
    first, second = scenes_of(studio.task_id)
    assert first["kind"] == "video" and os.path.isfile(first["material"])
    assert first["video"] == {
        "mode": "image",
        "file": os.path.basename(first["material"]),
        "still": os.path.basename(picture),
    }
    assert "animate" not in first and first["locked"]
    # The picture is one click away in "Earlier media".
    assert [entry["material"] for entry in first["history"]] == [os.path.basename(picture)]
    # The worker was handed that picture, and a 4s scene's worth of frames.
    assert '"frames": 69' in open(first["material"], encoding="utf-8").read()
    assert "video" not in second and second["kind"] == "image"
    # Nothing of the work folder is left to show up among the pictures.
    assert not os.path.exists(os.path.join(os.path.dirname(picture), scene_video.WORK_DIR))


def test_a_clip_from_the_prompt_needs_no_picture(studio):
    scene_video.mark(studio.task_id, 1, "text")
    run_to_the_end(studio.task_id)
    scene = scenes_of(studio.task_id)[1]
    assert scene["video"]["mode"] == "text" and "still" not in scene["video"]


def test_a_scene_too_long_for_one_clip_is_refused_when_marked(studio):
    scenes = scenes_of(studio.task_id)
    scenes[0]["duration"] = scene_video.max_scene_seconds() + 1
    scene_manifest.save_scenes(studio.task_id, scenes)
    with pytest.raises(scene_manifest.SceneError, match="at most 9.7s"):
        scene_video.mark(studio.task_id, 0, "text")
    assert "animate" not in scenes_of(studio.task_id)[0]


def test_footage_has_no_picture_to_animate(studio):
    scenes = scenes_of(studio.task_id)
    footage = os.path.join(os.path.dirname(scenes[0]["material"]), "stock.mp4")
    open(footage, "wb").write(b"x")
    scenes[0]["material"], scenes[0]["kind"] = footage, "video"
    scene_manifest.save_scenes(studio.task_id, scenes)
    with pytest.raises(scene_manifest.SceneError, match="no picture to animate"):
        scene_video.mark(studio.task_id, 0, "image")
    # From the prompt is still open to it.
    scene_video.mark(studio.task_id, 0, "text")


def test_a_mark_can_be_taken_off_and_nothing_marked_starts_nothing(studio):
    scene_video.mark(studio.task_id, 0, "image")
    scene_video.mark(studio.task_id, 0, "")
    assert "animate" not in scenes_of(studio.task_id)[0]
    with pytest.raises(scene_manifest.SceneError, match="no scene is marked"):
        scene_video.start(studio.task_id)


def test_every_picture_is_animated_in_one_go(studio):
    scenes = scenes_of(studio.task_id)
    scenes[0]["duration"] = scene_video.max_scene_seconds() + 1
    scene_manifest.save_scenes(studio.task_id, scenes)

    # Asking what would happen changes nothing.
    plan = scene_video.pictures(studio.task_id)
    assert plan["scenes"] == [scene["index"] for scene in scenes[1:]]
    assert [one["scene"] for one in plan["skipped"]] == [0]
    assert "at most 9.7s" in plan["skipped"][0]["reason"]
    assert not any("animate" in scene for scene in scenes_of(studio.task_id))

    studio.gate.write_text("open")
    scene_video.start(studio.task_id, everything=True)
    wait_until(lambda: not scene_video.running(), what="the batch to end")
    after = scenes_of(studio.task_id)
    # The scene too long for a clip stays a picture; every other one moves.
    assert "video" not in after[0]
    assert all(scene["video"]["mode"] == "image" for scene in after[1:])
    # Nothing is left to animate, and the finished ones are not done twice.
    assert scene_video.pictures(studio.task_id)["scenes"] == []


def test_animating_everything_leaves_real_photos_alone(studio):
    """A photograph from the web used as it is, or a picture the user uploaded,
    is a real picture chosen on purpose: "all pictures" does not pick it."""
    scenes = scenes_of(studio.task_id)
    scenes[0]["source"] = "local"
    scenes[0]["reference"] = {"provider": "upload", "file": "photo.png"}
    scene_manifest.save_scenes(studio.task_id, scenes)

    assert scene_video.pictures(studio.task_id) == {
        "scenes": [scene["index"] for scene in scenes[1:]], "skipped": [],
    }
    # It can still be marked by hand.
    scene_video.mark(studio.task_id, 0, "image")
    assert scenes_of(studio.task_id)[0]["animate"] == "image"


def test_animating_everything_keeps_a_choice_made_by_hand(studio):
    scene_video.mark(studio.task_id, 0, "text")
    assert 0 not in scene_video.pictures(studio.task_id)["scenes"]
    studio.gate.write_text("open")
    scene_video.start(studio.task_id, everything=True)
    wait_until(lambda: not scene_video.running(), what="the batch to end")
    assert scenes_of(studio.task_id)[0]["video"]["mode"] == "text"


def test_no_picture_is_drawn_while_a_batch_runs_but_the_rest_carries_on(studio):
    from app.services import publish_metadata

    scenes = scenes_of(studio.task_id)
    scenes[0]["keyword"] = "HOLD the door"
    scene_manifest.save_scenes(studio.task_id, scenes)
    scene_video.mark(studio.task_id, 0, "text")
    scene_video.start(studio.task_id)
    wait_until(lambda: scene_video.snapshot().get("current"), what="the clip to start")

    # Everything that draws a picture waits, in this video and in any other:
    # the reason is the graphics card, and there is one.
    for drawing in (
        lambda: scene_editor.check_regenerate(studio.task_id, 1),
        lambda: scene_regen_queue.enqueue_prompt(studio.task_id, 1),
        lambda: publish_metadata.generate_thumbnail(studio.task_id, prompt="a cover"),
        scene_editor._require_free_card,
        # A second batch, and deleting the video the clips are being written to.
        lambda: scene_video.start(studio.task_id),
        lambda: scene_editor.delete_video(studio.task_id),
    ):
        with pytest.raises(scene_editor.SceneBusyError):
            drawing()

    # The rest of the editor carries on: scenes are edited, more are marked for
    # the next batch, and another video is not held up at all.
    scene_editor.update_scene(studio.task_id, 1, keyword="other")
    scene_video.mark(studio.task_id, 1, "text")
    scene_editor._require_idle(studio.task_id)
    scene_editor._require_idle("some-other-task")
    scene_video.refuse_for_task("some-other-task")

    studio.gate.write_text("open")
    wait_until(lambda: not scene_video.running(), what="the batch to end")
    # The clip landed on its scene although the video was edited meanwhile.
    after = scenes_of(studio.task_id)
    assert after[0]["video"]["mode"] == "text" and after[1]["keyword"] == "other"
    assert after[1]["animate"] == "text"
    scene_editor.check_regenerate(studio.task_id, 1)


def test_one_failed_clip_does_not_take_the_others_with_it(studio):
    scenes = scenes_of(studio.task_id)
    scenes[0]["keyword"] = "FAIL this one"
    scene_manifest.save_scenes(studio.task_id, scenes)
    scene_video.mark(studio.task_id, 0, "text")
    scene_video.mark(studio.task_id, 1, "text")

    result = run_to_the_end(studio.task_id)

    assert (result["state"], result["done"], result["failed"]) == ("done", 1, 1)
    assert "no room" in result["clips"][0]["error"]
    first, second = scenes_of(studio.task_id)
    # Still marked, so the next batch tries it again; its picture is untouched.
    assert first["animate"] == "text" and first["kind"] == "image"
    assert second["kind"] == "video"


def test_a_worker_that_dies_is_reported_and_does_not_hang_the_editor(studio):
    scenes = scenes_of(studio.task_id)
    scenes[0]["keyword"] = "CRASH"
    scene_manifest.save_scenes(studio.task_id, scenes)
    scene_video.mark(studio.task_id, 0, "text")

    result = run_to_the_end(studio.task_id)

    assert result["state"] == "done" and result["failed"] == 1
    assert "exit code 3" in result["clips"][0]["error"]
    scene_editor.update_scene(studio.task_id, 0, keyword="fine again")


def test_stopping_keeps_what_is_made_and_leaves_the_rest_marked(studio):
    scenes = scenes_of(studio.task_id)
    scenes[1]["keyword"] = "HOLD here"
    scene_manifest.save_scenes(studio.task_id, scenes)
    scene_video.mark(studio.task_id, 0, "text")
    scene_video.mark(studio.task_id, 1, "text")
    scene_video.start(studio.task_id)
    wait_until(lambda: scene_video.snapshot()["done"] == 1, what="the first clip")

    scene_video.stop()
    wait_until(lambda: not scene_video.running(), what="the batch to stop")

    result = scene_video.snapshot()
    assert result["state"] == "stopped"
    first, second = scenes_of(studio.task_id)
    assert first["kind"] == "video"
    assert second["animate"] == "text" and second["kind"] == "image"


def test_pictures_still_being_drawn_hold_the_batch_back(studio, monkeypatch):
    scene_video.mark(studio.task_id, 0, "image")
    monkeypatch.setattr(scene_regen_queue, "snapshot", lambda task_id="": {"busy": True})
    with pytest.raises(scene_editor.SceneBusyError, match="still being drawn"):
        scene_video.start(studio.task_id)


def test_animate_all_asked_while_pictures_are_drawn_waits_for_them(studio, monkeypatch):
    drawing = {"busy": True}
    monkeypatch.setattr(scene_regen_queue, "snapshot",
                        lambda task_id="": {"busy": drawing["busy"], "jobs": []})
    monkeypatch.setattr(scene_video, "AFTER_PICTURES_POLL", 0.05)

    asked = scene_video.start(studio.task_id, everything=True)
    # Not refused, and nothing started or marked yet.
    assert asked["after_pictures"] == [studio.task_id]
    assert not scene_video.running()
    assert not any("animate" in scene for scene in scenes_of(studio.task_id))
    # Asking twice is the same as asking once.
    scene_video.start(studio.task_id, everything=True)
    assert scene_video.snapshot()["after_pictures"] == [studio.task_id]

    # The last picture is drawn: the batch starts by itself.
    studio.gate.write_text("open")
    drawing["busy"] = False
    wait_until(
        lambda: all("video" in scene for scene in scenes_of(studio.task_id)),
        what="every picture to become a video scene")
    assert scene_video.snapshot()["after_pictures"] == []


def test_waiting_for_the_pictures_can_be_cancelled(studio, monkeypatch):
    drawing = {"busy": True}
    monkeypatch.setattr(scene_regen_queue, "snapshot",
                        lambda task_id="": {"busy": drawing["busy"], "jobs": []})
    monkeypatch.setattr(scene_video, "AFTER_PICTURES_POLL", 0.05)

    scene_video.start(studio.task_id, everything=True)
    assert scene_video.forget(studio.task_id)["after_pictures"] == []
    drawing["busy"] = False
    time.sleep(0.4)
    assert not scene_video.running()
    assert not any("animate" in scene or "video" in scene
                   for scene in scenes_of(studio.task_id))


def test_the_record_does_not_outlive_the_clip_it_describes(studio):
    scene_video.mark(studio.task_id, 0, "image")
    run_to_the_end(studio.task_id)
    scenes = scenes_of(studio.task_id)
    picture = os.path.join(os.path.dirname(scenes[0]["material"]), "1.png")
    # Any other way of changing the picture just replaces the material.
    scenes[0]["material"] = picture
    scene_manifest.save_scenes(studio.task_id, scenes)
    assert "video" not in scenes_of(studio.task_id)[0]


def test_animating_again_starts_from_the_picture_not_from_the_clip(studio):
    picture = scenes_of(studio.task_id)[0]["material"]
    scene_video.mark(studio.task_id, 0, "image")
    run_to_the_end(studio.task_id)
    scene_video.dismiss()
    scene_video.mark(studio.task_id, 0, "image")
    run_to_the_end(studio.task_id)
    scene = scenes_of(studio.task_id)[0]
    assert scene["video"]["still"] == os.path.basename(picture)
    handed = open(scene["material"], encoding="utf-8").read()
    assert os.path.basename(picture) in handed


def test_earlier_media_tells_a_video_from_a_picture_and_puts_either_back(studio):
    from app.services import picture_shelf

    picture = os.path.basename(scenes_of(studio.task_id)[0]["material"])
    scene_video.mark(studio.task_id, 0, "image")
    run_to_the_end(studio.task_id)
    clip = os.path.basename(scenes_of(studio.task_id)[0]["material"])

    tiles = {tile["material"]: tile for tile in picture_shelf.shelf(studio.task_id)}
    assert (tiles[clip]["media"], tiles[clip]["video_mode"]) == ("video", "image")
    assert (tiles[picture]["media"], tiles[picture]["video_mode"]) == ("picture", "")

    # Back to the picture: the scene is no longer a video scene...
    scene_editor.restore_material(studio.task_id, 0, picture)
    scene = scenes_of(studio.task_id)[0]
    assert "video" not in scene and os.path.basename(scene["material"]) == picture
    # ...and back to the clip: it is one again, and still knows its picture.
    scene_editor.restore_material(studio.task_id, 0, clip)
    scene = scenes_of(studio.task_id)[0]
    assert scene["video"] == {"mode": "image", "file": clip, "still": picture}

    # A clip made before that was recorded is known by its name.
    scene_editor.restore_material(studio.task_id, 0, picture)
    scenes = scenes_of(studio.task_id)
    for entry in scenes[0]["history"]:
        entry.pop("video", None)
    scene_manifest.save_scenes(studio.task_id, scenes)
    scene_editor.restore_material(studio.task_id, 0, clip)
    assert scenes_of(studio.task_id)[0]["video"] == {"mode": "image", "file": clip}


def test_showing_a_scene_in_the_folder_points_at_the_image_itself(studio):
    picture = os.path.basename(scenes_of(studio.task_id)[0]["material"])
    assert scene_video.file_to_show(studio.task_id, 0) == {"file": picture, "what": "picture"}

    # A video scene made from a picture still points at that picture...
    scene_video.mark(studio.task_id, 0, "image")
    scene_video.mark(studio.task_id, 1, "text")
    studio.gate.write_text("open")
    run_to_the_end(studio.task_id)
    assert scene_video.file_to_show(studio.task_id, 0) == {"file": picture, "what": "picture"}
    # ...and one drawn from the prompt has no picture, so it shows its clip.
    clip = os.path.basename(scenes_of(studio.task_id)[1]["material"])
    assert scene_video.file_to_show(studio.task_id, 1) == {"file": clip, "what": "video"}


def test_your_own_picture_or_video_goes_on_a_scene_and_the_old_one_is_kept(
        studio, tmp_path, monkeypatch):
    import io
    import subprocess

    from PIL import Image

    from app.services import material_upload, picture_shelf
    from app.utils import utils

    staging = tmp_path / "uploads"
    staging.mkdir()
    monkeypatch.setattr(
        material_upload, "uploaded_material_dir", lambda create=True: str(staging))
    scenes = scenes_of(studio.task_id)
    scenes[0]["duration"] = 0.9
    scene_manifest.save_scenes(studio.task_id, scenes)
    before = os.path.basename(scenes[0]["material"])

    # A clip made somewhere else, long enough for its scene.
    clip = tmp_path / "from flow.mp4"
    subprocess.run(
        [utils.get_ffmpeg_binary(), "-v", "error", "-y", "-f", "lavfi", "-i",
         "testsrc=size=160x90:rate=10:duration=1", "-pix_fmt", "yuv420p", str(clip)],
        check=True)
    with open(clip, "rb") as handle:
        scene = scene_editor.upload_material(studio.task_id, 0, clip.name, handle)
    assert scene["kind"] == "video" and scene["locked"]
    folder = picture_shelf.task_folder(studio.task_id)
    assert os.path.dirname(os.path.realpath(scene["material"])) == os.path.realpath(folder)
    assert [entry["material"] for entry in scene["history"]] == [before]
    tiles = {tile["material"]: tile for tile in picture_shelf.shelf(studio.task_id)}
    assert tiles[os.path.basename(scene["material"])]["media"] == "video"
    # Nothing is left behind in the shared folder.
    assert os.listdir(staging) == []

    # A picture of their own.
    picture = io.BytesIO()
    Image.new("RGB", (64, 64), "red").save(picture, "PNG")
    picture.seek(0)
    scene = scene_editor.upload_material(studio.task_id, 1, "mine.png", picture)
    assert scene["kind"] == "image" and os.path.isfile(scene["material"])

    # Something that is neither is refused, and the scene is left alone.
    with pytest.raises(scene_manifest.SceneError):
        scene_editor.upload_material(studio.task_id, 1, "notes.mp4", io.BytesIO(b"not a video"))
    assert scenes_of(studio.task_id)[1]["material"] == scene["material"]


def test_an_uploaded_clip_loses_its_sound_and_is_slowed_to_cover_its_scene(
        studio, tmp_path, monkeypatch):
    import subprocess

    from app.services import material_upload, timeline
    from app.utils import utils

    staging = tmp_path / "uploads"
    staging.mkdir()
    monkeypatch.setattr(
        material_upload, "uploaded_material_dir", lambda create=True: str(staging))
    ffmpeg = utils.get_ffmpeg_binary()

    def has_sound(path):
        seen = subprocess.run([ffmpeg, "-hide_banner", "-i", path],
                              capture_output=True, text=True).stderr
        return "Audio:" in seen

    def set_length(index, seconds):
        scenes = scenes_of(studio.task_id)
        scenes[index]["duration"] = seconds
        scene_manifest.save_scenes(studio.task_id, scenes)

    clip = tmp_path / "loud.mp4"
    subprocess.run(
        [ffmpeg, "-v", "error", "-y", "-f", "lavfi", "-i",
         "testsrc=size=160x90:rate=24:duration=2", "-f", "lavfi", "-i",
         "sine=frequency=440:duration=2", "-pix_fmt", "yuv420p", "-shortest", str(clip)],
        check=True)
    assert has_sound(str(clip))

    # A three-second scene and a two-second clip: slowed to cover it.
    set_length(0, 3.0)
    with open(clip, "rb") as handle:
        scene = scene_editor.upload_material(studio.task_id, 0, clip.name, handle)
    assert scene["fit"]["changed"] and scene["fit"]["short"] == 0
    assert 1.5 < scene["fit"]["factor"] <= 1.6
    assert timeline.probe_duration(scene["material"]) >= 3.0
    assert not has_sound(scene["material"])
    # The clip as it was brought in is kept, silent, to go back to.
    original = scene["fitted"]["from"]
    assert original in [entry["material"] for entry in scene["history"]]
    folder = os.path.dirname(scene["material"])
    assert not has_sound(os.path.join(folder, original))

    # The scene is made longer: fitting again starts from the original, and
    # stops at half speed, saying how much is still uncovered.
    set_length(0, 6.0)
    again = scene_video.fit_own_clip(studio.task_id, 0)
    assert again["fitted"]["from"] == original
    assert again["fit"]["factor"] == 2.0 and again["fit"]["short"] > 1.5
    assert 3.7 < timeline.probe_duration(again["material"]) < 4.3

    # A picture is not a clip to slow down.
    with pytest.raises(scene_manifest.SceneError, match="not a video clip of your own"):
        scene_video.fit_own_clip(studio.task_id, 1)


def test_a_clip_longer_than_its_scene_can_be_sped_up_to_fit_but_only_when_asked(
        studio, tmp_path, monkeypatch):
    import subprocess

    from app.services import material_upload, timeline
    from app.utils import utils

    staging = tmp_path / "uploads"
    staging.mkdir()
    monkeypatch.setattr(
        material_upload, "uploaded_material_dir", lambda create=True: str(staging))
    clip = tmp_path / "long.mp4"
    subprocess.run(
        [utils.get_ffmpeg_binary(), "-v", "error", "-y", "-f", "lavfi", "-i",
         "testsrc=size=160x90:rate=24:duration=3", "-pix_fmt", "yuv420p", str(clip)],
        check=True)
    scenes = scenes_of(studio.task_id)
    scenes[0]["duration"] = 2.0
    scene_manifest.save_scenes(studio.task_id, scenes)

    # Uploading leaves a long clip as it is, and says how much is cut off.
    with open(clip, "rb") as handle:
        scene = scene_editor.upload_material(studio.task_id, 0, clip.name, handle)
    assert not scene["fit"]["changed"] and 0.9 < scene["fit"]["spare"] < 1.1
    assert "fitted" not in scene
    original = os.path.basename(scene["material"])

    # Asked to, it is played faster so all of it is seen.
    fitted = scene_video.fit_own_clip(studio.task_id, 0)
    assert fitted["fit"]["changed"] and 0.7 < fitted["fit"]["factor"] < 0.75
    assert fitted["fit"]["cut"] == 0 and fitted["fitted"]["from"] == original
    assert 2.0 <= timeline.probe_duration(fitted["material"]) < 2.4
    # It fits now: asking again changes nothing.
    assert not scene_video.fit_own_clip(studio.task_id, 0)["fit"]["changed"]

    # Double speed is the limit; past it the end is still cut, and says so.
    scenes = scenes_of(studio.task_id)
    scenes[0]["duration"] = 1.0
    scene_manifest.save_scenes(studio.task_id, scenes)
    most = scene_video.fit_own_clip(studio.task_id, 0)
    assert most["fit"]["factor"] == 0.5 and most["fit"]["cut"] > 0


def _held_clip(studio, monkeypatch, *, seconds, footage=4.0):
    """Scene 0 a drawn clip of `footage` seconds, on screen for `seconds`."""
    scenes = scenes_of(studio.task_id)
    scenes[0]["video"] = {"mode": "image", "file": os.path.basename(scenes[0]["material"])}
    scenes[0]["duration"] = seconds
    scenes[0]["cast"] = ["dave-character"]
    scene_manifest.save_scenes(studio.task_id, scenes)
    clip = scenes[0]["material"]
    real = scene_video.timeline.probe_duration
    monkeypatch.setattr(
        scene_video.timeline, "probe_duration",
        lambda path: footage if os.path.basename(path) == os.path.basename(clip) else real(path))
    return scenes[0]


def test_a_clip_the_narration_outlasts_gets_an_empty_scene_with_the_same_people(
        studio, monkeypatch):
    held = _held_clip(studio, monkeypatch, seconds=9.0)
    asked = []

    def suggest(task_id, index, *, direction="", current="", fresh=False):
        asked.append((index, direction, current))
        return "The same mechanic, now standing beside his truck."

    monkeypatch.setattr(scene_editor, "suggest_image_prompt", suggest)
    before = sum(scene["duration"] for scene in scenes_of(studio.task_id))

    result = scene_video.scenes_for_held_clips(studio.task_id)

    first, added, second = scenes_of(studio.task_id)
    assert first["video"]
    assert first["duration"] == 4.0 and first["material"] == held["material"]
    assert added["material"] == "" and added["duration"] == 5.0
    assert scene_manifest.pending_scenes([added]) == [added]
    assert added["cast"] == ["dave-character"]
    assert added["keyword"] == "The same mechanic, now standing beside his truck."
    # Rewritten from the prompt of the clip it follows, keeping its people.
    assert asked == [(1, scene_video._CONTINUES, held["keyword"])]
    # Nothing moves in time: the narration, subtitles and direction still fit.
    assert sum(scene["duration"] for scene in scenes_of(studio.task_id)) == before
    assert [one["seconds"] for one in result["added"]] == [5.0]
    assert "video" not in second and second["duration"] == 4.0


def test_a_short_hold_and_a_still_picture_are_left_as_they_are(studio, monkeypatch):
    _held_clip(studio, monkeypatch, seconds=4.0 + scene_video.LONGEST_HOLD - 0.1)
    scenes = scenes_of(studio.task_id)
    scenes[1]["duration"] = 30.0  # a picture is drawn again at any length
    scene_manifest.save_scenes(studio.task_id, scenes)

    assert scene_video.scenes_for_held_clips(studio.task_id)["added"] == []
    assert len(scenes_of(studio.task_id)) == 2


def test_when_no_prompt_can_be_written_the_new_scene_keeps_the_one_it_follows(
        studio, monkeypatch):
    held = _held_clip(studio, monkeypatch, seconds=8.0)

    def fail(*args, **kwargs):
        raise scene_manifest.SceneError("the language model is not running")

    monkeypatch.setattr(scene_editor, "suggest_image_prompt", fail)
    result = scene_video.scenes_for_held_clips(studio.task_id)

    assert scenes_of(studio.task_id)[1]["keyword"] == held["keyword"]
    assert "not running" in result["notes"][0]
