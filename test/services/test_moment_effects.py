"""Effects on a moment of the picture: flash, shake, glitch, black and white.

Pinned here:

* every effect in the catalogue is a filter chain the installed ffmpeg
  accepts, changes the picture during its moment, and leaves it alone before
  and after;
* the two that move the frame keep the video's length and frame size;
* an effect is a piece of the direction made by hand: placed on the words,
  with a length of its own, carried to the finishing pass, under the
  captions;
* a video with none has the filter chain it had.
"""

import subprocess
from pathlib import Path
from unittest.mock import patch

import numpy as np
import pytest

from app.services import direction_items, direction_preview, finishing, moment_effects
from app.utils import utils

from test.services.test_direction_items import _items, _words  # noqa: F401
from test.services.test_direction_preview import (  # noqa: F401 - fixtures
    _from_the_subtitles,
    _task,
    forgotten,
    task_root,
)

PAGE = Path(__file__).resolve().parents[2] / "resource/public/editor"
SIZE = (96, 160)


@pytest.fixture(autouse=True)
def timed_from_the_subtitles():
    with _from_the_subtitles():
        yield


@pytest.fixture(scope="module")
def source(tmp_path_factory):
    """Three seconds of a picture with colour, detail and movement."""
    path = tmp_path_factory.mktemp("fx") / "source.mp4"
    subprocess.run(
        [utils.get_ffmpeg_binary(), "-y", "-f", "lavfi", "-i",
         f"testsrc2=s={SIZE[0]}x{SIZE[1]}:r=10", "-t", "3",
         "-c:v", "libx264", "-pix_fmt", "yuv420p", str(path)],
        check=True, capture_output=True)
    return path


def _frames(source, filters):
    """Every frame of ``source`` through ``filters``, as RGB arrays."""
    chain = ",".join(filters + ["format=rgb24"])
    done = subprocess.run(
        [utils.get_ffmpeg_binary(), "-v", "error", "-i", str(source), "-vf", chain,
         "-f", "rawvideo", "-"], capture_output=True)
    assert done.returncode == 0, done.stderr.decode("utf-8", "replace")[-600:]
    data = np.frombuffer(done.stdout, dtype=np.uint8)
    return data.reshape(-1, SIZE[1], SIZE[0], 3).astype(int)


def _filters(effects):
    moving = moment_effects.moving_filter(effects, SIZE[0], SIZE[1], 10)
    return ([moving] if moving else []) + moment_effects.colour_filters(effects, SIZE[0])


class TestEveryEffect:
    @pytest.mark.parametrize("name", list(moment_effects.EFFECTS))
    def test_it_changes_its_moment_and_nothing_else(self, source, name):
        plain = _frames(source, ["null"])
        made = _frames(source, _filters([(1.0, 2.0, name, 1.0)]))

        # As long, and as large, as it was.
        assert made.shape == plain.shape
        changed = np.abs(made - plain).mean(axis=(1, 2, 3))
        # Frames 0-9 are before it, 10-19 in it, 20-29 after it.
        assert changed[2:9].max() < 1.5, f"{name} touches the picture before its moment"
        assert changed[22:29].max() < 1.5, f"{name} touches the picture after its moment"
        assert changed[11:19].max() > 3.0, f"{name} does nothing in its moment"

    def test_a_flash_is_brightest_where_it_starts_and_gone_by_its_end(self, source):
        plain = _frames(source, ["null"])
        made = _frames(source, _filters([(1.0, 2.0, "flash", 1.0)]))
        lift = (made - plain).mean(axis=(1, 2, 3))
        assert lift[10] > lift[14] > lift[18] > -1 and lift[10] > 40

    def test_black_and_white_has_no_colour(self, source):
        made = _frames(source, _filters([(1.0, 2.0, "bw", 1.0)]))
        inside = made[15]
        assert np.abs(inside[..., 0] - inside[..., 1]).mean() < 4
        assert np.abs(made[5][..., 0] - made[5][..., 1]).mean() > 20

    def test_a_stronger_one_does_more(self, source):
        plain = _frames(source, ["null"])
        light = _frames(source, _filters([(1.0, 2.0, "blur", 0.5)]))
        strong = _frames(source, _filters([(1.0, 2.0, "blur", 1.5)]))
        assert np.abs(strong[15] - plain[15]).mean() > np.abs(light[15] - plain[15]).mean()

    def test_a_shake_has_settled_by_its_end(self, source):
        plain = _frames(source, ["null"])
        made = _frames(source, _filters([(1.0, 2.0, "shake", 1.0)]))
        moved = np.abs(made - plain).mean(axis=(1, 2, 3))
        assert moved[11] > moved[19]

    def test_several_at_once_are_one_chain(self, source):
        made = _frames(source, _filters([
            (0.5, 1.0, "flash", 1.0), (0.5, 1.2, "shake", 1.2), (1.5, 2.5, "bw", 1.0),
            (1.6, 2.0, "punch", 1.0), (2.2, 2.8, "glitch", 1.0)]))
        assert len(made) == 30


class TestTheCatalogue:
    def test_none_means_no_filters(self):
        assert moment_effects.colour_filters([], 1080) == []
        assert moment_effects.moving_filter([], 1080, 1920, 30) == ""

    def test_a_video_with_none_has_the_chain_it_had(self):
        usual = finishing.picture_filters(look="clean", duration=30.0)
        assert usual == finishing.picture_filters(look="clean", duration=30.0, effects=[])
        assert "zoompan" not in usual

    def test_they_go_over_the_look_and_under_the_captions(self):
        chain = finishing.picture_filters(
            look="clean", duration=30.0, subtitle_file="captions.ass",
            effects=[(1.0, 2.0, "shake", 1.0), (3.0, 4.0, "negative", 1.0)])
        assert chain.index("zoompan=") < chain.index("negate=") < chain.index("ass=")

    def test_a_name_that_is_not_one_says_which_there_are(self):
        with pytest.raises(moment_effects.EffectError, match="one of flash, dip"):
            moment_effects.known("sparkles")
        with pytest.raises(moment_effects.EffectError, match="from the list"):
            moment_effects.known("")

    def test_strength_is_kept_within_reason(self):
        assert moment_effects.strength_of(9) == 1.5
        assert moment_effects.strength_of(0.1) == 0.5
        assert moment_effects.strength_of("lots") == 1.0


class TestOnTheTimeline:
    def test_it_lasts_as_long_as_its_kind_does_when_first_put(self, task_root):
        task_id = _task(task_root, directions=None)
        found = direction_items.add(task_id, "fx", 6.0, fx="flash")
        (item,) = _items(found, "fx")
        assert item["label"] == "Flash"
        assert item["end"] - item["start"] == pytest.approx(0.45, abs=0.01)
        (effect,) = found["fx"]
        assert (effect["name"], effect["strength"]) == ("flash", 1.0)
        assert (effect["start"], effect["end"]) == pytest.approx((6.0, 6.45), abs=0.01)

    def test_it_can_be_stretched_and_made_stronger(self, task_root):
        task_id = _task(task_root, directions=None)
        (item,) = _items(direction_items.add(task_id, "fx", 6.0, fx="bw"), "fx")
        found = direction_items.change(task_id, item["id"], end=11.0, strength=1.5)
        (effect,) = found["fx"]
        assert effect["end"] == pytest.approx(11.0, abs=0.01) and effect["strength"] == 1.5

    def test_the_render_is_given_it(self, task_root):
        task_id = _task(task_root, directions=None)
        found = direction_items.add(task_id, "fx", 6.0, 7.0, fx="shake", strength=1.2)
        rendered = finishing.directed_as_made(
            str(task_root / task_id), None, _words(task_root, task_id), found["duration"])
        ((start, end, name, strength),) = rendered.fx
        assert (name, strength) == ("shake", 1.2)
        assert (start, end) == pytest.approx((6.0, 7.0), abs=0.01)

    def test_it_is_seen_not_heard_so_it_does_not_need_sound_design(self, task_root):
        task_id = _task(task_root, directions=None)
        with patch.object(finishing.config, "finish",
                          {"word_timing": "cues", "sound_design": False}, create=True):
            found = direction_items.add(task_id, "fx", 6.0, fx="flash")
        assert found["state"] == "ready" and len(found["fx"]) == 1

    def test_it_has_to_be_one_of_the_catalogue(self, task_root):
        task_id = _task(task_root, directions=None)
        with pytest.raises(direction_items.DirectionError, match="is not an effect"):
            direction_items.add(task_id, "fx", 6.0, fx="sparkles")
        with pytest.raises(direction_items.DirectionError, match="from the list"):
            direction_items.add(task_id, "fx", 6.0)
        assert direction_preview.describe(task_id)["state"] == "none"


FX = (PAGE / "editor-fx.js").read_text(encoding="utf-8").replace("\r\n", "\n")
BY_HAND = (PAGE / "editor-direction.js").read_text(encoding="utf-8").replace("\r\n", "\n")
CAMERA = (PAGE / "editor-camera.js").read_text(encoding="utf-8").replace("\r\n", "\n")
EDITOR = (PAGE / "editor.js").read_text(encoding="utf-8").replace("\r\n", "\n")
HTML = (PAGE / "index.html").read_text(encoding="utf-8").replace("\r\n", "\n")


def _function(name, source=FX):
    return source.split(f"function {name}(")[1].split("\n}\n")[0]


class TestThePage:
    def test_its_file_is_loaded_before_the_editor(self):
        assert HTML.index('src="editor-fx.js"') < HTML.index('src="editor.js"')
        assert "initFx();" in EDITOR
        assert "applyFxPreview();" in _function("movePlayhead", EDITOR)

    def test_the_page_lists_the_same_effects_in_the_same_order(self):
        listed = [line.split('"')[1] for line in FX.split("const FX_EFFECTS = [")[1]
                  .split("];")[0].splitlines() if line.strip().startswith('["')]
        assert listed == list(moment_effects.EFFECTS)
        for name, (label, group, _seconds, _what) in moment_effects.EFFECTS.items():
            assert f'["{name}", "{label}", "{group}"' in FX

    def test_every_effect_is_drawn_in_the_preview(self):
        look = _function("fxLook")
        for name in moment_effects.EFFECTS:
            assert f'name === "{name}"' in look, name

    def test_the_shake_and_the_punch_use_the_renders_numbers(self):
        assert f"const FX_SHAKE_ZOOM = {moment_effects._SHAKE_ZOOM:g};" in FX
        assert f"const FX_PUNCH_ZOOM = {moment_effects._PUNCH_ZOOM:g};" in FX
        look = _function("fxLook")
        assert "2 * Math.PI * 17 * since" in look and "2 * Math.PI * 13 * since + 1" in look

    def test_an_effects_nudge_goes_over_the_camera_move(self):
        composed = _function("composePreviewTransform")
        assert 'state.fxTransform || ""} ${state.cameraTransform || ""}' in composed
        assert "composePreviewTransform();" in _function("applyCameraPreview", CAMERA)

    def test_one_can_be_seen_before_it_is_used(self):
        picker = _function("drawFxPicker")
        assert "tryFx(name, item.strength || 1)" in picker
        assert "requestAnimationFrame(step)" in _function("tryFx")

    def test_it_is_a_clip_on_the_direction_track_with_its_own_panel(self):
        assert 'kind: "fx"' in BY_HAND
        assert "drawFxPicker(says, item" in _function("drawDirectionItemPanel", BY_HAND)
        assert "{ fx: item.fx, strength: Number(item.strength) || 1 }" in BY_HAND
