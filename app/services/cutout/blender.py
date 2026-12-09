"""Find Blender and render one cutout scene with it.

Blender runs as a child process (``blender -b --factory-startup -P ...``), so a
crash in it never takes the app down, and its own Python never sees the app's.
``--factory-startup`` keeps the user's add-ons and preferences out of a render
(an add-on such as Blender MCP opens a socket on start).

Where Blender is
----------------
1. ``blender_path`` under ``[app]`` in config.toml;
2. ``BLENDER_PATH`` in the environment;
3. ``blender`` on PATH;
4. the newest ``blender-*`` folder under ``%LOCALAPPDATA%\\Programs\\Blender``
   (where a portable build is unpacked).
"""

from __future__ import annotations

import glob
import json
import os
import shutil
import subprocess
from typing import Callable, Optional

from loguru import logger

from app.config import config
from app.utils import utils

#: The renderer, run inside Blender.
RENDER_SCRIPT = os.path.join(utils.root_dir(), "local_services", "blender", "render_scene.py")
#: Lines the renderer prints for the app start with this.
_MARK = "@cutout "


class BlenderError(RuntimeError):
    """Blender is missing, or a render failed. The message says which."""


def _exe_name() -> str:
    return "blender.exe" if os.name == "nt" else "blender"


def find_blender() -> Optional[str]:
    named = str(config.app.get("blender_path", "") or os.environ.get("BLENDER_PATH", "")).strip()
    if named:
        named = os.path.expanduser(os.path.expandvars(named))
        if os.path.isdir(named):
            named = os.path.join(named, _exe_name())
        return named if os.path.isfile(named) else None
    on_path = shutil.which("blender")
    if on_path:
        return on_path
    local = os.environ.get("LOCALAPPDATA", "")
    if local:
        found = glob.glob(os.path.join(local, "Programs", "Blender", "blender-*", _exe_name()))
        if found:
            return sorted(found, key=_version_key)[-1]
    return None


def _version_key(path: str) -> tuple:
    folder = os.path.basename(os.path.dirname(path))
    parts = folder.replace("blender-", "").split("-")[0].split(".")
    return tuple(int(p) if p.isdigit() else 0 for p in parts)


def availability() -> dict:
    """{"ok", "blender", "reason"}: whether a scene can be rendered here."""
    found = find_blender()
    if not found:
        return {"ok": False, "blender": None,
                "reason": "Blender is not installed: install Blender 5.x, or set blender_path "
                          "under [app] in config.toml to blender.exe"}
    return {"ok": True, "blender": found, "reason": ""}


def command(scene: str, out: str, *, blender: str, engine: str = "EEVEE", scale: float = 1.0,
            samples: int = 32, keep_frames: bool = False, save_blend: str = "") -> list[str]:
    cmd = [blender, "-b", "--factory-startup", "--python-exit-code", "1",
           "-P", RENDER_SCRIPT, "--",
           "--scene", os.path.abspath(scene), "--out", os.path.abspath(out),
           "--engine", engine, "--scale", f"{scale:g}", "--samples", str(int(samples)),
           "--ffmpeg", utils.get_ffmpeg_binary()]
    if keep_frames:
        cmd.append("--keep-frames")
    if save_blend:
        cmd += ["--save-blend", os.path.abspath(save_blend)]
    return cmd


def parse(line: str) -> Optional[dict]:
    """A renderer line for the app, or None for Blender's own output."""
    if not line.startswith(_MARK):
        return None
    try:
        found = json.loads(line[len(_MARK):])
    except ValueError:
        return None
    return found if isinstance(found, dict) else None


def render(scene: str, out: str, *, engine: str = "EEVEE", scale: float = 1.0, samples: int = 32,
           keep_frames: bool = False, save_blend: str = "", timeout: float = 3600,
           on_event: Optional[Callable[[dict], None]] = None) -> dict:
    """Render ``scene`` (a scene JSON) to ``out`` (an MP4). Returns the "done" event.

    Raises BlenderError with the renderer's own message when it fails.
    """
    blender = find_blender()
    if not blender:
        raise BlenderError(availability()["reason"])
    if not os.path.isfile(scene):
        raise BlenderError(f"no scene file at {scene}")
    cmd = command(scene, out, blender=blender, engine=engine, scale=scale, samples=samples,
                  keep_frames=keep_frames, save_blend=save_blend)
    logger.info(f"cutout render: {os.path.basename(scene)} -> {out}")
    done: Optional[dict] = None
    error = ""
    tail: list[str] = []
    process = subprocess.Popen(
        cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
        encoding="utf-8", errors="replace",
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    try:
        assert process.stdout is not None
        for raw in process.stdout:
            line = raw.rstrip()
            event = parse(line)
            if event is None:
                if line:
                    tail = (tail + [line])[-20:]
                continue
            if event.get("kind") == "done":
                done = event
            elif event.get("kind") == "error":
                error = str(event.get("text") or "")
            if on_event:
                on_event(event)
        process.wait(timeout=timeout)
    except subprocess.TimeoutExpired as exc:
        process.kill()
        raise BlenderError(f"Blender did not finish within {timeout:.0f} s") from exc
    finally:
        if process.poll() is None:
            process.kill()
    if process.returncode != 0 or done is None:
        detail = error or "\n".join(tail[-8:]) or f"exit code {process.returncode}"
        raise BlenderError(f"the render failed: {detail}")
    return done
