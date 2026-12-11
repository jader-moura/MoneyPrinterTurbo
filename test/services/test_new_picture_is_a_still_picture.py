"""A scene marked "Animate this picture" is a still picture again once a new
picture is drawn for it.

The mark was put on the picture the scene had. A new picture has not been
looked at yet, and animating it in the next batch costs minutes of the card
for a clip nobody asked for. A scene marked to be made into a video from its
prompt does not use the picture, so it stays marked.
"""

from unittest.mock import patch

from app.services import material, scene_editor, scene_manifest

from test.services.test_cast import a_video, idle_and_answering  # noqa: F401
from test.services.test_new_video import saved  # noqa: F401 - fixture
from test.services.test_prompt_review_before_drawing import (  # noqa: F401
    no_cross_post,
    task_root,
)


def mark(task_id, index, mode):
    scenes = scene_manifest.load(task_id)["scenes"]
    scenes[index]["animate"] = mode
    scene_manifest.save_scenes(task_id, scenes)


def marks(task_id):
    return [scene.get("animate", "") for scene in scene_manifest.load(task_id)["scenes"]]


def draw(task_root, task_id, index):
    clip = task_root / task_id / "drawn.mp4"
    clip.write_bytes(b"x")
    with patch.object(material, "download_videos", return_value=[str(clip)]):
        return scene_editor.regenerate_material(task_id, index)


def test_a_new_picture_takes_the_mark_off(task_root):
    task_id = a_video(task_root)
    mark(task_id, 2, "image")
    mark(task_id, 1, "image")
    assert "animate" not in draw(task_root, task_id, 2)
    assert marks(task_id)[2] == ""
    # Only the scene that was drawn again.
    assert marks(task_id)[1] == "image"


def test_a_video_from_the_prompt_stays_marked(task_root):
    task_id = a_video(task_root)
    mark(task_id, 2, "text")
    draw(task_root, task_id, 2)
    assert marks(task_id)[2] == "text"
