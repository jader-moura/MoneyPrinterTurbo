"""The shape of a sound, for the editor's timeline to draw.

Why
---
The Voice track showed the narration as boxes of text and the Music track as
one long bar. Where a sentence really starts, where the narrator breathes and
where the music swells could only be found by playing it. An editor shows the
sound itself.

What it gives
-------------
``peaks(path)``: how loud the file is, :data:`PER_SECOND` times a second, as
whole numbers from 0 to 100 (100 is about the loudest the file gets, so a
quiet recording is still readable). It is small enough to send whole: twenty
minutes is under 50,000 numbers.

Decoding a long file takes a second or two, so the result is kept in the
cache folder, named after the file's path, size and time. A narration that is
recorded again, or has a pause spliced in, is a different file and is read
again.
"""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import threading

import numpy as np

from app.utils import utils

#: How many numbers a second of sound becomes.
PER_SECOND = 40
#: Decoded at this rate, mono: the shape needs no more.
_RATE = 8000
_lock = threading.Lock()


class WaveformError(ValueError):
    """This file's sound cannot be read. Says why."""


def _decode(path: str) -> np.ndarray:
    try:
        done = subprocess.run(
            [utils.get_ffmpeg_binary(), "-nostdin", "-v", "error", "-i", path,
             "-vn", "-f", "s16le", "-acodec", "pcm_s16le", "-ar", str(_RATE),
             "-ac", "1", "-"],
            capture_output=True, timeout=600,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise WaveformError(f"the sound cannot be read: {exc}") from exc
    if done.returncode != 0 or not done.stdout:
        raise WaveformError(
            "the sound cannot be read: "
            + done.stderr.decode("utf-8", "replace").strip()[-300:])
    samples = np.frombuffer(done.stdout, dtype=np.int16)
    return samples


def shape(samples: np.ndarray, rate: int = _RATE) -> list:
    """The loudest moment of each 1/:data:`PER_SECOND` of a second, 0 to 100."""
    step = max(1, rate // PER_SECOND)
    count = len(samples) // step
    if not count:
        return []
    loud = np.abs(samples[: count * step].astype(np.int32)).reshape(count, step).max(axis=1)
    # Against the loudest the file gets, leaving out a stray click.
    top = float(np.percentile(loud, 99.5)) or float(loud.max()) or 1.0
    return np.clip(np.rint(loud / top * 100.0), 0, 100).astype(int).tolist()


def peaks(path: str) -> dict:
    """``{"per_second", "duration", "peaks"}`` for a sound file."""
    if not path or not os.path.isfile(path):
        raise WaveformError("there is no sound file to read")
    stat = os.stat(path)
    key = hashlib.sha1(
        f"{os.path.abspath(path)}|{stat.st_size}|{int(stat.st_mtime)}|{PER_SECOND}"
        .encode("utf-8")).hexdigest()
    cached = os.path.join(utils.storage_dir("cache/waveforms", create=True), f"{key}.json")
    try:
        with open(cached, encoding="utf-8") as handle:
            return json.load(handle)
    except (OSError, ValueError):
        pass
    # One at a time: two requests for a long file would decode it twice.
    with _lock:
        try:
            with open(cached, encoding="utf-8") as handle:
                return json.load(handle)
        except (OSError, ValueError):
            pass
        samples = _decode(path)
        found = {
            "per_second": PER_SECOND,
            "duration": round(len(samples) / _RATE, 3),
            "peaks": shape(samples),
        }
        partial = f"{cached}.{os.getpid()}.{threading.get_ident()}.part"
        with open(partial, "w", encoding="utf-8") as handle:
            json.dump(found, handle)
        os.replace(partial, cached)
        return found
