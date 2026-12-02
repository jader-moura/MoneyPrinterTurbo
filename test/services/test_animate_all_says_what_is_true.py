""" "Animate all pictures" must not say a video's pictures are animated when
they are not.

What happened: a video's pictures had been marked and were being animated,
but the page had been loaded before that. Asked to animate all, the server
answered "nothing to add" (true: they were all marked already) and the page,
still holding the old scene list, said "Every picture in this video is
already a video scene" over a timeline of still pictures.

Pinned here:

* before it answers that there is nothing to animate, the page reads the
  video again, and shows the batch if one is running for this video;
* "already a video scene" is only said when every scene is one; pictures
  that "animate all" leaves alone on purpose (photos, uploads, maps) are
  named, with how to animate one of them.
"""

from pathlib import Path

EDITOR = (Path(__file__).resolve().parents[2]
          / "resource/public/editor/editor.js").read_text(encoding="utf-8").replace("\r\n", "\n")


def _function(name):
    return EDITOR.split(f"function {name}(")[1].split("\n}\n")[0]


def _asking():
    return EDITOR.split('ui.animateAll.addEventListener("click", async () => {')[1] \
        .split("\n});\n")[0]


class TestBeforeItSaysThereIsNothingToAnimate:
    def test_the_video_is_read_again_first(self):
        asked = _asking()
        nothing = asked.split("if (!pictures.scenes.length && !markedScenes().length) {")[1]
        said = nothing.index("say(nothingToAnimate(pictures)")
        assert nothing.index("await refresh();") < said
        assert nothing.index("await adoptVideoBatch();") < said

    def test_a_batch_running_for_this_video_is_shown_instead(self):
        nothing = _asking().split("if (!pictures.scenes.length && !markedScenes().length) {")[1]
        assert "video.running && video.task_id === state.taskId" in nothing
        assert "drawVideoBatch(video);" in nothing
        assert "are being animated now" in nothing

    def test_pictures_marked_since_the_page_was_loaded_are_offered(self):
        nothing = _asking().split("if (!pictures.scenes.length && !markedScenes().length) {")[1]
        assert "if (markedScenes().length) { askForVideoScenes(pictures); return; }" in nothing


class TestWhatItSays:
    def test_already_a_video_scene_only_when_every_scene_is_one(self):
        said = _function("nothingToAnimate")
        assert "!scene.video && !scene.animate" in said
        assert 'if (!still.length) return "Every picture in this video is already a video scene.";' \
            in said

    def test_the_pictures_left_alone_on_purpose_are_named(self):
        said = _function("nothingToAnimate")
        assert "still.join(\", \")" in said
        assert "leaves as they are" in said and "Video clip" in said
