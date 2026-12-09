"""Cutout animation: the renderer is found and driven, and blink overlays line up.

What these hold
---------------
* A closed-eyes copy of a head, moved and made noisy the way an edit model
  does, becomes an overlay that covers the eyes and nothing else: the shift is
  undone, so there is no visible box when it is shown over the open eyes.
* Blender is found where the config says, or reported missing with a reason,
  and is always started with the user's add-ons and preferences left out.
* A failed render says why, from the renderer's own message.

Blender itself is not started here, except by the one test that renders a
real scene, which runs only with CUTOUT_RENDER_TEST=1 (it takes a minute and
the graphics card).
"""

import os
import sys
import textwrap

import numpy as np
import pytest
from PIL import Image

from app.services.cutout import blender, overlays, placeholders


def test_a_blink_overlay_covers_the_eyes_and_only_the_eyes(tmp_path):
    folder = placeholders.character(str(tmp_path / "elder"))
    report = overlays.extract(os.path.join(folder, "head.png"), str(tmp_path / "out"),
                              {"eyes": {"closed": os.path.join(folder, "raw", "head_eyes_closed.png")}})

    assert report["ok"]
    variant = report["groups"]["eyes"]["variants"]["closed"]
    # The stand-in edit moved the head down 2 and left 1: it is moved back.
    assert variant["shift"] == [-2, 1]
    x0, y0, x1, y1 = report["groups"]["eyes"]["bbox"]
    # The eyes are drawn at x 412..612, y 360..450: the overlay is there and
    # no bigger than the eyes plus the grown, feathered edge.
    assert 380 <= x0 <= 420 and 600 <= x1 <= 640
    assert 330 <= y0 <= 372 and 440 <= y1 <= 480
    alpha = np.asarray(Image.open(variant["file"]))[..., 3]
    assert alpha[:300].max() == 0 and alpha[500:].max() == 0


def test_an_edit_that_changed_the_whole_head_is_reported(tmp_path):
    head = tmp_path / "head.png"
    other = tmp_path / "other.png"
    Image.new("RGBA", (200, 200), (200, 150, 100, 255)).save(head)
    Image.new("RGBA", (200, 200), (20, 150, 250, 255)).save(other)
    report = overlays.extract(str(head), str(tmp_path / "out"), {"eyes": {"closed": str(other)}})
    assert not report["ok"]
    assert "warning" in report["groups"]["eyes"]["variants"]["closed"]


def test_holes_inside_a_mask_are_filled_and_specks_dropped():
    ring = np.zeros((20, 20), bool)
    ring[5:15, 5:15] = True
    ring[8:12, 8:12] = False
    filled = overlays.fill_holes(ring)
    assert filled[8:12, 8:12].all()
    assert filled.sum() == 100  # the ring and its hole, nothing outside
    speck = np.zeros((20, 20), bool)
    speck[3, 3] = True
    speck[10:16, 10:16] = True
    kept = overlays.drop_specks(speck)
    assert not kept[3, 3] and kept[12, 12]


def test_blender_is_taken_from_the_config(tmp_path, monkeypatch):
    exe = tmp_path / ("blender.exe" if os.name == "nt" else "blender")
    exe.write_text("")
    monkeypatch.setitem(blender.config.app, "blender_path", str(tmp_path))
    assert blender.find_blender() == str(exe)
    monkeypatch.setitem(blender.config.app, "blender_path", str(tmp_path / "nothing.exe"))
    assert blender.find_blender() is None
    assert not blender.availability()["ok"]
    with pytest.raises(blender.BlenderError, match="not installed"):
        blender.render(str(tmp_path / "scene.json"), str(tmp_path / "out.mp4"))


def test_blender_starts_without_the_users_add_ons():
    cmd = blender.command("scene.json", "out.mp4", blender="blender.exe", scale=0.5)
    assert cmd[:4] == ["blender.exe", "-b", "--factory-startup", "--python-exit-code"]
    assert blender.RENDER_SCRIPT in cmd and os.path.isfile(blender.RENDER_SCRIPT)
    assert cmd[cmd.index("--scale") + 1] == "0.5"
    assert os.path.isabs(cmd[cmd.index("--scene") + 1])


def test_only_the_renderers_own_lines_are_read():
    assert blender.parse('@cutout {"kind": "frame", "frame": 3, "frames": 9}')["frame"] == 3
    assert blender.parse("Fra:3 Mem:12M rendering") is None
    assert blender.parse("@cutout not json") is None


def _fake_blender(tmp_path, monkeypatch, body: str):
    """A stand-in for Blender: a Python script that prints what the renderer prints."""
    script = tmp_path / "fake_blender.py"
    script.write_text(textwrap.dedent(body))
    monkeypatch.setattr(blender, "find_blender", lambda: sys.executable)
    monkeypatch.setattr(blender, "command", lambda *a, **k: [sys.executable, str(script)])
    scene = tmp_path / "scene.json"
    scene.write_text("{}")
    return str(scene)


def test_a_failed_render_says_why(tmp_path, monkeypatch):
    scene = _fake_blender(tmp_path, monkeypatch, """
        import sys
        print("Blender 5.3.1")
        print('@cutout {"kind": "error", "text": "FileNotFoundError: no head.png"}')
        sys.exit(1)
    """)
    with pytest.raises(blender.BlenderError, match="no head.png"):
        blender.render(scene, str(tmp_path / "out.mp4"))


def test_a_render_reports_its_frames_and_its_end(tmp_path, monkeypatch):
    scene = _fake_blender(tmp_path, monkeypatch, """
        print('@cutout {"kind": "start", "frames": 2, "fps": 12, "seconds": 0.2}')
        print('@cutout {"kind": "frame", "frame": 1, "frames": 2}')
        print('@cutout {"kind": "frame", "frame": 2, "frames": 2}')
        print('@cutout {"kind": "done", "out": "x.mp4", "seconds": 0.2}')
    """)
    seen = []
    done = blender.render(scene, str(tmp_path / "out.mp4"), on_event=seen.append)
    assert done["out"] == "x.mp4"
    assert [e["kind"] for e in seen] == ["start", "frame", "frame", "done"]


@pytest.mark.skipif(os.environ.get("CUTOUT_RENDER_TEST") != "1" or not blender.find_blender(),
                    reason="renders with Blender: set CUTOUT_RENDER_TEST=1")
def test_a_real_scene_renders(tmp_path):
    import json
    import wave

    placeholders.character(str(tmp_path / "characters" / "elder"))
    placeholders.background(str(tmp_path / "backgrounds"))
    with wave.open(str(tmp_path / "narration.wav"), "wb") as w:
        w.setnchannels(1), w.setsampwidth(2), w.setframerate(22050)
        w.writeframes(b"\0\0" * 22050)
    scene = {"fps": 12, "resolution": [640, 360], "tail": 0.5,
             "narration": {"audio": "narration.wav", "start": 0.2},
             "background": [{"image": "backgrounds/village_far.png", "depth": 8, "blur": 4}],
             "characters": [{"id": "elder", "path": "characters/elder", "x": 0, "ground": -5,
                             "height": 8, "gestures": [{"t": 0.3, "part": "arm_l", "rotate": 30}]}]}
    (tmp_path / "scene.json").write_text(json.dumps(scene))
    done = blender.render(str(tmp_path / "scene.json"), str(tmp_path / "out.mp4"), samples=8)
    assert os.path.getsize(done["out"]) > 1000
    assert abs(done["seconds"] - 1.7) < 0.01
