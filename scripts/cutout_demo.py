"""Render the cutout test scene: placeholder art, a real narration, Blender.

    .venv/Scripts/python.exe scripts/cutout_demo.py --audio narration.mp3 [--seconds 9.04]
        [--out storage/cutout/demo] [--scale 0.5] [--engine EEVEE]

The scene has everything step 1 checks: the narration, blinks, one character
raising an arm on the second sentence, a second one sliding in from the right,
and a slow camera push-in over a far and a near (blurred) background.
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app.services.cutout import blender, placeholders  # noqa: E402
from app.utils import utils  # noqa: E402


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--audio", required=True, help="a narration file; its start is used")
    ap.add_argument("--seconds", type=float, default=0, help="use only this much of it")
    ap.add_argument("--gesture-at", type=float, default=5.4, help="when the arm goes up (s)")
    ap.add_argument("--out", default=utils.storage_dir("cutout/demo"))
    ap.add_argument("--scale", type=float, default=1.0)
    ap.add_argument("--engine", default="EEVEE", choices=["EEVEE", "CYCLES"])
    ap.add_argument("--save-blend", action="store_true")
    a = ap.parse_args()

    out = os.path.abspath(a.out)
    os.makedirs(os.path.join(out, "audio"), exist_ok=True)
    narration = os.path.join(out, "audio", "narration.wav")
    cut = ["-t", f"{a.seconds:.3f}"] if a.seconds else []
    subprocess.run([utils.get_ffmpeg_binary(), "-loglevel", "error", "-y", "-i", a.audio, *cut,
                    "-ac", "1", "-ar", "44100", narration], check=True)

    placeholders.character(os.path.join(out, "characters", "elder"))
    placeholders.character(os.path.join(out, "characters", "shepherd"),
                           robe=(70, 110, 160, 255), cloth=(150, 120, 80, 255), seed=5)
    placeholders.background(os.path.join(out, "backgrounds"))

    scene = {
        "fps": 12,
        "resolution": [1920, 1080],
        "style": "smooth",
        "seed": 7,
        "tail": 0.6,
        "narration": {"audio": "audio/narration.wav", "start": 0.3},
        "background": [
            {"image": "backgrounds/village_far.png", "depth": 8, "blur": 6},
            {"image": "backgrounds/village_near.png", "depth": -3, "blur": 3, "overscan": 1.3},
        ],
        "characters": [
            {"id": "elder", "path": "characters/elder", "x": -2.5, "ground": -5.2, "height": 8.5,
             "gestures": [{"t": a.gesture_at, "part": "arm_l", "rotate": 35,
                           "in": 0.25, "hold": 1.5, "out": 0.3}]},
            {"id": "shepherd", "path": "characters/shepherd", "x": 3.5, "ground": -5.2,
             "height": 8.0, "flip": True,
             "moves": [{"t": 0, "x": 11}, {"t": 0.8, "x": 11}, {"t": 2.3, "x": 3.5}]},
        ],
        "camera": [
            {"t": 0, "x": 0, "y": 0, "zoom": 1.0},
            {"t": max(a.seconds, 9.0), "x": -1.0, "y": 0.2, "zoom": 1.15},
        ],
    }
    scene_path = os.path.join(out, "scene.json")
    with open(scene_path, "w", encoding="utf-8") as f:
        json.dump(scene, f, indent=2)

    video = os.path.join(out, "cutout_test.mp4")
    started = time.time()

    def show(event: dict) -> None:
        kind = event.get("kind")
        if kind == "start":
            print(f"rendering {event['frames']} frames ({event['seconds']} s at {event['fps']} fps)")
        elif kind == "frame" and (event["frame"] % 24 == 0 or event["frame"] == event["frames"]):
            print(f"  frame {event['frame']}/{event['frames']}  {time.time() - started:.0f} s")
        elif kind in ("encoding", "warning", "error"):
            print(f"  {kind}: {event.get('text', '')}")

    blend = os.path.join(out, "scene.blend") if a.save_blend else ""
    done = blender.render(scene_path, video, engine=a.engine, scale=a.scale,
                          save_blend=blend, on_event=show)
    print(f"done in {time.time() - started:.0f} s: {done['out']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
