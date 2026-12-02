"""Sound effects for the direction: a whoosh, a riser, a heartbeat, a camera
shutter, placed on the timeline like an impact.

Why
---
The direction had one sound to land on a moment, the impact. A cut that wants
a whoosh, a reveal that wants a riser before it, a tense stretch that wants a
heartbeat had nothing. An editor's worth is in what its menus hold, so this is
a catalogue, not a mechanism.

Where the sounds come from
--------------------------
Two places, and the editor shows them as one list:

* **Made here** (:data:`MADE`): the abstract ones, synthesised the way the
  impact and the wind are. No licence to think about, the same on every
  machine, levels chosen to sit under a narration.
* **Files** in ``storage/sfx``: recorded sounds, which cannot be synthesised
  convincingly (a door, a keyboard, rain). Any ``.wav``/``.mp3``/``.ogg``/
  ``.flac`` put there is offered. A folder is a group ("real world/door
  knock.wav"). A ``sounds.json`` beside the files may give each a label,
  where it lands and who made it::

      {"door knock.wav": {"label": "Door knock", "lands": 0.0,
                          "credit": "Joseph Sardin, BigSoundBank (CC0)"}}

Where a sound "lands"
---------------------
A riser belongs *before* the moment it is put on: it has to end there. So
each sound says how many seconds into itself its point is (``lands``): 0 for
a hit, its whole length for a riser. The editor places the point; the render
starts the sound that much earlier.
"""

from __future__ import annotations

import hashlib
import json
import os
import threading
from typing import Callable, Dict, List, Optional, Tuple

import numpy as np
from loguru import logger

from app.services import sound_design
from app.utils import utils

RATE = sound_design.SAMPLE_RATE
#: What a recorded file's loudest moment is brought to, so that a quiet
#: recording and a hot one sit at the same level beside the narration.
FILE_PEAK_DB = -9.0
#: And what its average level is held under. A knock is all peak and a rain is
#: all average: by its peak alone the rain would come out far louder than the
#: knock. Whichever of the two asks for less is the one that is followed.
FILE_RMS_DB = -28.0
#: A quiet recording is not turned up by more than this: past it, what comes
#: up is the hiss of the room it was recorded in.
FILE_BOOST_DB = 6.0
_EXTENSIONS = (".wav", ".mp3", ".ogg", ".flac", ".m4a")
_lock = threading.Lock()


class SoundEffectError(ValueError):
    """There is no such sound, or its file cannot be read. Says which."""


# ---------------------------------------------------------------------------
# Building blocks
# ---------------------------------------------------------------------------
def _time(seconds: float) -> np.ndarray:
    return np.arange(int(seconds * RATE)) / RATE


def _noise(seed: int, seconds: float, low: float, high: float, slope: float = 1.0):
    count = int(seconds * RATE)
    return sound_design._shaped_noise(np.random.default_rng(seed), count, low, high, slope)


def _stereo(left: np.ndarray, right: Optional[np.ndarray] = None) -> np.ndarray:
    return np.stack([left, left if right is None else right], axis=1)


def _edges(sound: np.ndarray, start: float = 0.005, end: float = 0.03) -> np.ndarray:
    """A few milliseconds in and out, so that nothing starts or stops on a click."""
    count = len(sound)
    head, tail = min(count, int(start * RATE)), min(count, int(end * RATE))
    shape = np.ones(count)
    if head:
        shape[:head] = np.linspace(0.0, 1.0, head)
    if tail:
        shape[-tail:] *= np.linspace(1.0, 0.0, tail)
    return sound * (shape[:, None] if sound.ndim == 2 else shape)


def _level(sound: np.ndarray, peak_db: float) -> np.ndarray:
    return sound / (np.max(np.abs(sound)) + 1e-12) * 10.0 ** (peak_db / 20.0)


def _sweep(seconds: float, start: float, end: float, curve: float = 1.0) -> np.ndarray:
    """A sine whose pitch goes from ``start`` to ``end`` hertz."""
    time = _time(seconds)
    along = (time / seconds) ** curve
    pitch = start * (end / start) ** along
    return np.sin(2.0 * np.pi * np.cumsum(pitch) / RATE)


def _swept_noise(seed: int, seconds: float, low: Tuple[float, float],
                 high: Tuple[float, float]) -> np.ndarray:
    """Noise whose band slides from ``(low[0], high[0])`` to ``(low[1],
    high[1])``: made of a few fixed bands cross-faded, which is what a
    filter sweep sounds like."""
    count = int(seconds * RATE)
    steps = 8
    along = np.linspace(0.0, 1.0, count)
    sound = np.zeros(count)
    for step in range(steps):
        at = step / (steps - 1)
        band = _noise(seed + step, seconds,
                      low[0] * (low[1] / low[0]) ** at, high[0] * (high[1] / high[0]) ** at)
        sound += band * np.clip(1.0 - np.abs(along - at) * (steps - 1), 0.0, 1.0)
    return sound


# ---------------------------------------------------------------------------
# The sounds made here
# ---------------------------------------------------------------------------
def _whoosh(seconds: float, seed: int) -> np.ndarray:
    time = _time(seconds)
    middle = 0.55 * seconds
    swell = np.exp(-((time - middle) / (0.2 * seconds)) ** 2)
    left = _swept_noise(seed, seconds, (180.0, 700.0), (1400.0, 6500.0)) * swell
    right = _swept_noise(seed + 50, seconds, (180.0, 700.0), (1400.0, 6500.0)) * swell
    # It crosses from one side to the other as it passes.
    pan = np.clip(time / seconds, 0.0, 1.0)
    return _stereo(left * np.sqrt(1.0 - 0.6 * pan), right * np.sqrt(0.4 + 0.6 * pan))


def _riser(seconds: float, seed: int) -> np.ndarray:
    time = _time(seconds)
    grow = (time / seconds) ** 2.2
    air = _swept_noise(seed, seconds, (200.0, 1800.0), (1200.0, 9000.0))
    tone = _sweep(seconds, 110.0, 880.0, 1.6) + 0.5 * _sweep(seconds, 165.0, 1320.0, 1.6)
    tremble = 1.0 + 0.25 * np.sin(2.0 * np.pi * (4.0 + 14.0 * time / seconds) * time)
    left = (air + 0.35 * tone) * grow * tremble
    right = (_swept_noise(seed + 9, seconds, (200.0, 1800.0), (1200.0, 9000.0))
             + 0.35 * tone) * grow * tremble
    # Cut dead at its top: what it rises to is the moment itself.
    return _edges(_stereo(left, right), 0.01, 0.012)


def _reverse_swell(seconds: float, seed: int) -> np.ndarray:
    time = _time(seconds)
    grow = np.exp((time - seconds) * 5.0 / seconds * 1.6)
    wash = _noise(seed, seconds, 300.0, 7000.0, 1.4)
    ring = sum(np.sin(2.0 * np.pi * pitch * time) / (n + 1)
               for n, pitch in enumerate((196.0, 293.7, 392.0, 587.3)))
    left = (wash + 0.5 * ring) * grow
    right = (_noise(seed + 3, seconds, 300.0, 7000.0, 1.4) + 0.5 * ring) * grow
    return _edges(_stereo(left, right), 0.01, 0.012)


def _sub_drop(seconds: float, seed: int) -> np.ndarray:
    time = _time(seconds)
    body = _sweep(seconds, 150.0, 32.0, 0.5) * np.exp(-time * 2.2)
    # A second voice an octave up: a phone speaker has no 40 Hz.
    upper = _sweep(seconds, 300.0, 64.0, 0.5) * np.exp(-time * 3.5)
    return _stereo((body + 0.35 * upper) * (1.0 - np.exp(-time * 300.0)))


def _boom(seconds: float, seed: int) -> np.ndarray:
    time = _time(seconds)
    sub = _sweep(seconds, 70.0, 34.0, 0.4) * np.exp(-time * 1.2)
    left = sub + 0.5 * _noise(seed, seconds, 50.0, 420.0, 2.0) * np.exp(-time * 3.0) \
        + 0.12 * _noise(seed + 1, seconds, 200.0, 2500.0, 2.0) * np.exp(-time * 9.0)
    right = sub + 0.5 * _noise(seed + 2, seconds, 50.0, 420.0, 2.0) * np.exp(-time * 3.0) \
        + 0.12 * _noise(seed + 3, seconds, 200.0, 2500.0, 2.0) * np.exp(-time * 9.0)
    return _stereo(left, right) * (1.0 - np.exp(-time * 400.0))[:, None]


def _braam(seconds: float, seed: int) -> np.ndarray:
    time = _time(seconds)
    # A stack of slightly detuned saws on a low note, opening and closing.
    voices = np.zeros(len(time))
    for detune in (-0.07, -0.03, 0.0, 0.04, 0.08):
        for octave, weight in ((1, 1.0), (2, 0.6), (3, 0.3)):
            pitch = 55.0 * octave * 2.0 ** (detune / 12.0)
            phase = (pitch * time) % 1.0
            voices += weight * (2.0 * phase - 1.0)
    shape = np.minimum(1.0, time / 0.08) * np.exp(-np.maximum(0.0, time - 0.9) * 1.6)
    growl = 1.0 + 0.2 * np.sin(2.0 * np.pi * 27.5 * time)
    left = voices * shape * growl + 0.3 * _noise(seed, seconds, 60.0, 500.0, 1.5) * shape
    right = voices * shape * growl + 0.3 * _noise(seed + 1, seconds, 60.0, 500.0, 1.5) * shape
    # The saws are bright: take the top off so it is a horn, not a buzz.
    spectrum = np.fft.rfft(_stereo(left, right), axis=0)
    frequency = np.fft.rfftfreq(len(time), 1.0 / RATE)
    spectrum *= (1.0 / (1.0 + (frequency / 1400.0) ** 4))[:, None]
    return np.fft.irfft(spectrum, len(time), axis=0)


def _heartbeat(seconds: float, seed: int) -> np.ndarray:
    count = int(seconds * RATE)
    sound = np.zeros(count)
    # Two beats a little apart, about 66 a minute.
    for start in np.arange(0.0, seconds - 0.4, 0.9):
        for delay, weight, pitch in ((0.0, 1.0, 62.0), (0.27, 0.72, 52.0)):
            at = int((start + delay) * RATE)
            time = _time(0.22)[: max(0, count - at)]
            thump = np.sin(2.0 * np.pi * pitch * time * (1.0 + 0.6 * np.exp(-time * 40.0)))
            sound[at: at + len(time)] += weight * thump * np.exp(-time * 22.0)
    upper = np.sign(sound) * np.abs(sound) ** 0.6
    return _edges(_stereo(sound + 0.25 * upper), 0.002, 0.2)


def _clock_tick(seconds: float, seed: int) -> np.ndarray:
    count = int(seconds * RATE)
    sound = np.zeros(count)
    rng = np.random.default_rng(seed)
    for number, start in enumerate(np.arange(0.0, seconds - 0.1, 0.5)):
        at = int(start * RATE)
        time = _time(0.06)[: max(0, count - at)]
        pitch = 2600.0 if number % 2 == 0 else 2100.0
        click = (np.sin(2.0 * np.pi * pitch * time) + 0.6 * rng.standard_normal(len(time)))
        sound[at: at + len(time)] += click * np.exp(-time * 180.0)
        body = np.sin(2.0 * np.pi * 420.0 * time) * np.exp(-time * 90.0)
        sound[at: at + len(time)] += 0.4 * body
    return _stereo(sound)


def _drone(seconds: float, seed: int) -> np.ndarray:
    time = _time(seconds)
    count = len(time)
    rng = np.random.default_rng(seed)

    def one(offset: float) -> np.ndarray:
        tone = sum(
            weight * np.sin(2.0 * np.pi * (pitch + offset) * time
                            + 2.0 * np.sin(2.0 * np.pi * 0.11 * (n + 1) * time))
            for n, (pitch, weight) in enumerate(
                ((55.0, 1.0), (82.4, 0.6), (110.0, 0.5), (164.8, 0.25), (58.3, 0.5))))
        return tone + 0.6 * sound_design._shaped_noise(rng, count, 60.0, 600.0, 2.2)

    swell = sound_design._wander(rng, count, 0.3, 0.55)
    return _edges(_stereo(one(0.0) * swell, one(0.35) * swell), 1.2, 1.8)


def _ear_ring(seconds: float, seed: int) -> np.ndarray:
    time = _time(seconds)
    ring = (np.sin(2.0 * np.pi * 6100.0 * time)
            + 0.5 * np.sin(2.0 * np.pi * 6145.0 * time)
            + 0.25 * np.sin(2.0 * np.pi * 9200.0 * time))
    shape = np.minimum(1.0, time / 0.4) * np.exp(-np.maximum(0.0, time - 1.0) * 0.9)
    return _stereo(ring * shape)


def _beep(seconds: float, seed: int) -> np.ndarray:
    """A heart monitor: four beeps, a second apart."""
    count = int(seconds * RATE)
    sound = np.zeros(count)
    for start in np.arange(0.0, seconds - 0.2, 1.0):
        at = int(start * RATE)
        time = _time(0.13)[: max(0, count - at)]
        sound[at: at + len(time)] += _edges(np.sin(2.0 * np.pi * 960.0 * time), 0.004, 0.01)
    return _stereo(sound)


def _flatline(seconds: float, seed: int) -> np.ndarray:
    time = _time(seconds)
    return _edges(_stereo(np.sin(2.0 * np.pi * 960.0 * time)), 0.004, 0.6)


def _static(seconds: float, seed: int) -> np.ndarray:
    count = int(seconds * RATE)
    rng = np.random.default_rng(seed)
    hiss = sound_design._shaped_noise(rng, count, 800.0, 9000.0, 0.2)
    # Crackle: a scatter of loud single samples, as a detuned radio has.
    crackle = np.where(rng.random(count) > 0.9985, rng.standard_normal(count) * 2.5, 0.0)
    flutter = 0.6 + 0.4 * sound_design._wander(rng, count, 9.0, 0.2)
    return _edges(_stereo((hiss + crackle) * flutter), 0.01, 0.05)


def _tape_rewind(seconds: float, seed: int) -> np.ndarray:
    time = _time(seconds)
    count = len(time)
    rng = np.random.default_rng(seed)
    chatter = sound_design._shaped_noise(rng, count, 900.0, 7000.0, 0.6)
    # The squeal of speech played backwards and fast, rising as the reel empties.
    squeal = np.sin(2.0 * np.pi * np.cumsum(
        (700.0 + 1500.0 * time / seconds)
        * (1.0 + 0.35 * np.sin(2.0 * np.pi * 23.0 * time))) / RATE)
    wobble = 0.5 + 0.5 * np.abs(np.sin(2.0 * np.pi * (9.0 + 10.0 * time / seconds) * time))
    return _edges(_stereo((0.7 * chatter + 0.6 * squeal) * wobble), 0.02, 0.04)


#: ``name: (label, group, seconds, where it lands, peak dB, how it is made)``.
#: The order is the order the editor lists them in.
MADE: Dict[str, Tuple[str, str, float, float, float, Callable[[float, int], np.ndarray]]] = {
    "whoosh": ("Whoosh", "Movement", 0.7, 0.38, -9.0, _whoosh),
    "whoosh_long": ("Long whoosh", "Movement", 1.5, 0.82, -10.0, _whoosh),
    "riser_short": ("Riser, 2 seconds", "Movement", 2.0, 2.0, -9.0, _riser),
    "riser_long": ("Riser, 4 seconds", "Movement", 4.0, 4.0, -9.0, _riser),
    "reverse_swell": ("Reverse swell", "Movement", 2.5, 2.5, -10.0, _reverse_swell),
    "sub_drop": ("Sub drop", "Movement", 2.2, 0.0, -7.0, _sub_drop),
    "boom": ("Boom", "Movement", 4.0, 0.0, -7.0, _boom),
    "braam": ("Braam", "Movement", 3.5, 0.0, -10.0, _braam),
    "heartbeat": ("Heartbeat", "Tension", 5.4, 0.0, -8.0, _heartbeat),
    "clock_tick": ("Clock ticking", "Tension", 6.0, 0.0, -16.0, _clock_tick),
    "drone": ("Low drone", "Tension", 12.0, 0.0, -16.0, _drone),
    "ear_ring": ("Ear ringing", "Tension", 4.5, 0.0, -20.0, _ear_ring),
    "monitor_beep": ("Heart monitor", "Tension", 4.0, 0.0, -18.0, _beep),
    "flatline": ("Flatline", "Tension", 3.5, 0.0, -22.0, _flatline),
    "static": ("Radio static", "Tension", 1.6, 0.0, -14.0, _static),
    "tape_rewind": ("Tape rewind", "Tension", 1.4, 1.4, -14.0, _tape_rewind),
}


def made(name: str) -> np.ndarray:
    """One of the sounds made here: stereo, 48 kHz, at its own level."""
    if name not in MADE:
        raise SoundEffectError(f"no such sound effect: {name!r}")
    _label, _group, seconds, _lands, peak, make = MADE[name]
    seed = int(hashlib.sha1(name.encode("utf-8")).hexdigest()[:6], 16)
    return _level(make(seconds, seed), peak)


# ---------------------------------------------------------------------------
# Recorded files
# ---------------------------------------------------------------------------
def folder() -> str:
    return utils.storage_dir("sfx", create=True)


def _decode(path: str) -> np.ndarray:
    # Imported here: waveform decodes with the same ffmpeg the rest uses.
    from app.services import waveform

    try:
        return waveform._decode(path)
    except waveform.WaveformError as exc:
        raise SoundEffectError(str(exc)) from exc


def _measured(path: str) -> dict:
    """How long a file is and how loud its loudest moment is. Decoded once
    and remembered until the file changes."""
    stat = os.stat(path)
    key = f"{os.path.abspath(path)}|{stat.st_size}|{int(stat.st_mtime)}|2"
    index = os.path.join(utils.storage_dir("cache", create=True), "sfx-files.json")
    with _lock:
        try:
            with open(index, encoding="utf-8") as handle:
                known = json.load(handle)
        except (OSError, ValueError):
            known = {}
        if key in known:
            return known[key]
        samples = _decode(path)
        loud = np.abs(samples.astype(np.float64))
        top = float(loud.max()) if len(samples) else 0.0
        mean = float(np.sqrt(np.mean(loud ** 2))) if len(samples) else 0.0
        found = {
            "seconds": round(len(samples) / 8000.0, 3),
            "peak_db": round(20.0 * np.log10(max(top, 1.0) / 32768.0), 2),
            "rms_db": round(20.0 * np.log10(max(mean, 1.0) / 32768.0), 2),
        }
        known[key] = found
        partial = f"{index}.{os.getpid()}.{threading.get_ident()}.part"
        with open(partial, "w", encoding="utf-8") as handle:
            json.dump(known, handle)
        os.replace(partial, index)
        return found


def _first_upper(text) -> str:
    """"door knock" is "Door knock"; "Ambulance siren (French)" stays as it is."""
    text = str(text or "").strip()
    return text[:1].upper() + text[1:]


def _notes(directory: str) -> dict:
    try:
        with open(os.path.join(directory, "sounds.json"), encoding="utf-8") as handle:
            found = json.load(handle)
    except (OSError, ValueError):
        return {}
    return found if isinstance(found, dict) else {}


def _files() -> List[dict]:
    root = folder()
    found = []
    for directory, _folders, names in os.walk(root):
        notes = _notes(directory)
        relative = os.path.relpath(directory, root).replace("\\", "/")
        for name in sorted(names):
            if not name.lower().endswith(_EXTENSIONS):
                continue
            path = os.path.join(directory, name)
            note = notes.get(name) if isinstance(notes.get(name), dict) else {}
            try:
                measured = _measured(path)
            except (OSError, SoundEffectError) as exc:
                logger.warning(f"the sound effect {path} is left out: {exc}")
                continue
            if measured["seconds"] <= 0:
                continue
            stem = os.path.splitext(name)[0]
            try:
                lands = min(measured["seconds"], max(0.0, float(note.get("lands") or 0.0)))
            except (TypeError, ValueError):
                lands = 0.0
            found.append({
                "name": "file:" + (name if relative == "." else f"{relative}/{name}"),
                "label": _first_upper(
                    note.get("label") or stem.replace("_", " ").replace("-", " ")),
                "group": _first_upper(note.get("group") or (
                    "Recorded" if relative == "." else relative.split("/")[0])),
                "seconds": measured["seconds"],
                "lands": round(lands, 3),
                "source": "file",
                "credit": str(note.get("credit") or ""),
                # What brings its loudest moment to the common level.
                "gain_db": round(min(FILE_PEAK_DB - measured["peak_db"],
                                     FILE_RMS_DB - measured["rms_db"],
                                     FILE_BOOST_DB), 2),
                "path": path,
            })
    return found


# ---------------------------------------------------------------------------
# The catalogue
# ---------------------------------------------------------------------------
def catalogue() -> List[dict]:
    """Every sound that can be put on the timeline: the ones made here, then
    the recorded files. ``[{"name", "label", "group", "seconds", "lands",
    "source", "credit"}]``."""
    found = [
        {"name": name, "label": label, "group": group, "seconds": seconds,
         "lands": lands, "source": "made", "credit": "", "gain_db": 0.0}
        for name, (label, group, seconds, lands, _peak, _make) in MADE.items()
    ]
    for entry in _files():
        found.append({key: value for key, value in entry.items() if key != "path"})
    # A group is listed once: a recorded heartbeat goes with the made one.
    order: List[str] = []
    for entry in found:
        if entry["group"] not in order:
            order.append(entry["group"])
    return sorted(found, key=lambda entry: order.index(entry["group"]))


def known(name: str) -> dict:
    """The catalogue's entry for a sound, with the file it is read from."""
    name = str(name or "")
    if name in MADE:
        label, group, seconds, lands, _peak, _make = MADE[name]
        return {"name": name, "label": label, "group": group, "seconds": seconds,
                "lands": lands, "source": "made", "credit": "", "gain_db": 0.0,
                "path": made_file(name)}
    for entry in _files():
        if entry["name"] == name:
            return entry
    raise SoundEffectError(f"no such sound effect: {name!r}")


def _plain(text) -> str:
    return "_".join("".join(
        char if char.isalnum() else " " for char in str(text or "").lower()).split())


def find(text) -> str:
    """The catalogue's name for a sound written the way a person would:
    its name (``riser_short``), its label ("Riser, 2 seconds") or, for a
    recorded file, the file's name without its folder (``door_knock``)."""
    wanted = _plain(text)
    if not wanted:
        raise SoundEffectError("no sound effect was named")
    for entry in catalogue():
        name = entry["name"]
        stem = os.path.splitext(name.split("/")[-1].replace("file:", ""))[0]
        if wanted in (_plain(name), _plain(entry["label"]), _plain(stem)):
            return name
    raise SoundEffectError(f"no such sound effect: {text!r}")


def made_file(name: str) -> str:
    """A sound made here, as a WAV in the cache folder; written once. The
    file's name carries what it was made from, so a changed recipe is a new
    file."""
    if name not in MADE:
        raise SoundEffectError(f"no such sound effect: {name!r}")
    _label, _group, seconds, lands, peak, make = MADE[name]
    recipe = hashlib.sha1(
        f"{name}|{seconds}|{lands}|{peak}|{make.__code__.co_code.hex()}".encode("utf-8")
    ).hexdigest()[:10]
    path = os.path.join(
        utils.storage_dir("cache/sound-effects", create=True), f"{name}-{recipe}.wav")
    if not os.path.isfile(path):
        with _lock:
            if not os.path.isfile(path):
                partial = f"{path}.{os.getpid()}.{threading.get_ident()}.part"
                sound_design.write_wav(partial, made(name))
                os.replace(partial, path)
    return path
