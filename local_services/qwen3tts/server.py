"""Qwen3-TTS narration server: reads text in a saved voice, and makes voices.

Run from this folder's venv (the app starts it when a narration needs it and
stops it after; see app/services/qwen3_tts.py):

    .venv/Scripts/python.exe server.py --port 4125 --idle-exit 180

A voice is a folder under voices/: a short reference recording and what it
says (voice.json). Qwen copies the voice from those two on every request, so
a voice is made in one of two ways:

- from a recording: any audio of one person speaking. It is cut to at most
  REFERENCE_MAX seconds, at a sentence end, and Whisper writes down what it
  says (unless the transcript is given).
- from a description: the VoiceDesign model reads a sample sentence in a
  voice described in words ("a deep, calm male narrator"). Each try sounds
  different; the one kept becomes the voice's reference recording.

Only one model is on the graphics card at a time (each is about 4.5 GB), and
the process exits after --idle-exit seconds without a request, so nothing is
held while the pictures are drawn.
"""

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

import numpy as np
import soundfile as sf
import torch
import uvicorn
from fastapi import FastAPI, File, Form, HTTPException, UploadFile
from fastapi.responses import FileResponse, Response
from pydantic import BaseModel, Field

HERE = Path(__file__).parent
sys.path.insert(0, str(HERE))
import takes  # noqa: E402 - beside this file
VOICES = Path(os.environ.get("QWEN3_TTS_VOICES") or HERE / "voices")
DRAFTS = HERE / "outputs" / "drafts"
BASE_MODEL = os.environ.get("QWEN3_TTS_BASE_MODEL", "Qwen/Qwen3-TTS-12Hz-1.7B-Base")
DESIGN_MODEL = os.environ.get("QWEN3_TTS_DESIGN_MODEL", "Qwen/Qwen3-TTS-12Hz-1.7B-VoiceDesign")
SAMPLE_RATE = 24000
# A longer reference is read again for every sentence and slows every one.
REFERENCE_MAX = 15.0
REFERENCE_MIN = 3.0
NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9 _]{0,39}$")
GENDERS = ("Female", "Male", "")
LANGUAGES = ("auto", "english", "portuguese", "spanish", "french", "german",
             "italian", "russian", "japanese", "korean", "chinese")

app = FastAPI(title="Qwen3-TTS narration server")
_gpu = threading.Lock()
_model = {"kind": "", "model": None}
_prompts: dict = {}
_last_request = time.monotonic()
# Requests being answered: a long recording is not idleness.
_busy = 0


# --------------------------------------------------------------------------
# models
# --------------------------------------------------------------------------

def _load(kind: str):
    """The model of this kind, loaded; the other one is put away first."""
    if _model["kind"] == kind:
        return _model["model"]
    _unload()
    from qwen_tts import Qwen3TTSModel

    name = BASE_MODEL if kind == "base" else DESIGN_MODEL
    started = time.monotonic()
    _model["model"] = Qwen3TTSModel.from_pretrained(
        name, device_map="cuda:0", dtype=torch.bfloat16, attn_implementation="sdpa"
    )
    _model["kind"] = kind
    print(f"loaded {name} in {time.monotonic() - started:.0f}s", flush=True)
    return _model["model"]


def _unload() -> None:
    _prompts.clear()
    _model["model"] = None
    _model["kind"] = ""
    torch.cuda.empty_cache()


# --------------------------------------------------------------------------
# voices
# --------------------------------------------------------------------------

def _folder(name: str) -> Path:
    """The folder of a saved voice, matched without regard to case (Windows
    folders are not case-sensitive, so two names differing only in case
    would be one folder)."""
    wanted = (name or "").strip().lower()
    if VOICES.is_dir():
        for folder in VOICES.iterdir():
            if folder.is_dir() and folder.name.lower() == wanted:
                return folder
    raise HTTPException(404, f"there is no voice called {name!r}")


def _meta(folder: Path) -> dict:
    return json.loads((folder / "voice.json").read_text(encoding="utf-8"))


def _check_new_name(name: str, gender: str) -> str:
    name = " ".join((name or "").split())
    if not NAME.match(name):
        raise HTTPException(400, "a voice name is 1 to 40 letters, digits, spaces "
                                 "or underscores, and starts with a letter or digit")
    if gender not in GENDERS:
        raise HTTPException(400, "gender is Female, Male or empty")
    try:
        _folder(name)
    except HTTPException:
        return name
    raise HTTPException(409, f"there is already a voice called {name!r}")


def _save_voice(name: str, gender: str, audio: np.ndarray, transcript: str,
                **more) -> dict:
    folder = VOICES / name
    folder.mkdir(parents=True)
    sf.write(folder / "reference.wav", audio, SAMPLE_RATE)
    meta = {
        "name": name, "gender": gender, "transcript": transcript,
        "seconds": round(len(audio) / SAMPLE_RATE, 1),
        "created": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        **more,
    }
    (folder / "voice.json").write_text(json.dumps(meta, indent=2, ensure_ascii=False),
                                       encoding="utf-8")
    return meta


def _prompt(model, name: str):
    """The voice made ready for Qwen, kept until the recording changes."""
    folder = _folder(name)
    reference = folder / "reference.wav"
    stamp = reference.stat().st_mtime
    held = _prompts.get(folder.name)
    if held and held[0] == stamp:
        return held[1]
    meta = _meta(folder)
    prompt = model.create_voice_clone_prompt(
        ref_audio=str(reference), ref_text=meta.get("transcript") or None,
        # With no transcript only the voice's timbre is copied, not its way of
        # speaking: better than refusing.
        x_vector_only_mode=not meta.get("transcript"),
    )
    _prompts[folder.name] = (stamp, prompt)
    return prompt


# --------------------------------------------------------------------------
# audio
# --------------------------------------------------------------------------

def _ffmpeg(*args: str) -> None:
    done = subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", *args],
                          capture_output=True, text=True)
    if done.returncode != 0:
        raise HTTPException(400, f"ffmpeg: {done.stderr.strip()[:300]}")


def _decode(path: Path) -> np.ndarray:
    """Any audio or video file as mono 24 kHz samples."""
    out = path.with_suffix(".decoded.wav")
    _ffmpeg("-i", str(path), "-vn", "-ac", "1", "-ar", str(SAMPLE_RATE), str(out))
    audio, _ = sf.read(out, dtype="float32")
    out.unlink(missing_ok=True)
    return audio


def _transcribe(audio: np.ndarray, language: str = "",
                heard_at: int = SAMPLE_RATE) -> tuple[list, str]:
    """Whisper's segments (start, end, text) and the language it heard (or
    was told: ``pt`` from ``pt-BR``). On the processor: the graphics card is
    kept for Qwen."""
    import librosa
    from faster_whisper import WhisperModel

    whisper = WhisperModel("small", device="cpu", compute_type="int8")
    at16k = librosa.resample(audio, orig_sr=heard_at, target_sr=16000)
    hint = (language or "").split("-")[0].lower() or None
    segments, info = whisper.transcribe(at16k, language=hint)
    return [(s.start, s.end, s.text.strip()) for s in segments], info.language


def _encode(audio: np.ndarray, sr: int, speed: float, fmt: str) -> bytes:
    with tempfile.TemporaryDirectory() as tmp:
        raw = Path(tmp) / "raw.wav"
        sf.write(raw, audio, sr)
        out = Path(tmp) / f"out.{fmt}"
        speed = max(0.5, min(2.0, float(speed or 1.0)))
        tempo = [] if abs(speed - 1.0) < 0.01 else ["-filter:a", f"atempo={speed:.3f}"]
        _ffmpeg("-i", str(raw), *tempo, str(out))
        return out.read_bytes()


# --------------------------------------------------------------------------
# routes
# --------------------------------------------------------------------------

@app.middleware("http")
async def _note_request(request, call_next):
    global _last_request, _busy
    _last_request = time.monotonic()
    _busy += 1
    try:
        return await call_next(request)
    finally:
        _busy -= 1
        _last_request = time.monotonic()


@app.get("/health")
def health():
    return {"status": "healthy", "loaded": _model["kind"]}


@app.get("/voices")
def list_voices():
    found = []
    if VOICES.is_dir():
        for folder in sorted(VOICES.iterdir(), key=lambda p: p.name.lower()):
            if (folder / "voice.json").is_file():
                found.append(_meta(folder))
    return {"voices": found}


class Speech(BaseModel):
    input: str = Field(min_length=1, max_length=4000)
    voice: str
    model: str = "qwen3-tts"
    language: str = "auto"
    speed: float = 1.0
    response_format: str = "mp3"


@app.post("/v1/audio/speech")
def speech(body: Speech):
    fmt = body.response_format if body.response_format in ("mp3", "wav") else "mp3"
    language = body.language.lower() if body.language.lower() in LANGUAGES else "auto"
    voice = body.voice
    if voice.endswith(("-Female", "-Male")):
        voice = voice.rsplit("-", 1)[0]
    with _gpu:
        model = _load("base")
        started = time.monotonic()
        text = takes.as_a_sentence(body.input)
        prompt = _prompt(model, voice)
        rate = {"sr": SAMPLE_RATE}

        def make(attempt):
            # Made again, it is given the text whole rather than a piece at
            # a time: that way the model did not repeat itself, measured.
            wavs, sr = model.generate_voice_clone(
                text=text, language=language, voice_clone_prompt=prompt,
                max_new_tokens=takes.most_frames(text),
                non_streaming_mode=attempt > 1,
            )
            rate["sr"] = sr
            return wavs[0], len(wavs[0]) / sr

        def hear(recording):
            segments, _ = _transcribe(
                np.asarray(recording, dtype=np.float32),
                takes.HEARD_AS.get(language, ""), heard_at=rate["sr"])
            return " ".join(said for _, _, said in segments)

        # The model sometimes repeats a word or never stops; see ``takes``.
        audio = takes.best_take(
            text, make, hear, note=lambda said: print(f"{voice}: {said}", flush=True))
        print(f"{voice}: {len(audio) / rate['sr']:.1f}s of audio in "
              f"{time.monotonic() - started:.1f}s", flush=True)
    media = "audio/mpeg" if fmt == "mp3" else "audio/wav"
    return Response(_encode(audio, rate["sr"], body.speed, fmt), media_type=media)


def _locale(value: str) -> str:
    """``pt-BR``, ``pt`` or ``""``: a language tag, nothing else kept."""
    value = (value or "").strip()
    return value if re.fullmatch(r"[A-Za-z]{2,3}(-[A-Za-z0-9]{2,4})?", value) else ""


@app.post("/voices/recording")
def voice_from_recording(
    file: UploadFile = File(...),
    name: str = Form(...),
    gender: str = Form(""),
    transcript: str = Form(""),
    language: str = Form(""),
):
    """``language`` is what the voice speaks, as the person chose it (pt-BR);
    without it, what Whisper hears."""
    name = _check_new_name(name, gender)
    chosen = _locale(language)
    with tempfile.TemporaryDirectory() as tmp:
        upload = Path(tmp) / ("upload" + Path(file.filename or "").suffix[:8])
        with open(upload, "wb") as out:
            shutil.copyfileobj(file.file, out)
        audio = _decode(upload)
    if len(audio) / SAMPLE_RATE < REFERENCE_MIN:
        raise HTTPException(400, f"the recording is shorter than {REFERENCE_MIN:.0f} "
                                 "seconds; Qwen needs a few seconds of speech")
    transcript = " ".join(transcript.split())
    language = chosen
    if not transcript or len(audio) / SAMPLE_RATE > REFERENCE_MAX:
        segments, heard = _transcribe(audio, chosen)
        language = chosen or heard
        if not segments:
            raise HTTPException(400, "no speech was heard in the recording")
        # Whole sentences up to REFERENCE_MAX: a cut mid-word would teach Qwen
        # to end its own sentences that way.
        kept = [s for s in segments if s[1] <= REFERENCE_MAX] or segments[:1]
        start, end = kept[0][0], min(kept[-1][1] + 0.15, len(audio) / SAMPLE_RATE)
        audio = audio[int(start * SAMPLE_RATE): int(end * SAMPLE_RATE)]
        if not transcript or len(kept) < len(segments):
            transcript = " ".join(s[2] for s in kept)
    # Quiet or loud uploads alike: a reference near full scale.
    peak = float(np.max(np.abs(audio))) or 1.0
    audio = (audio / peak * 0.9).astype("float32")
    return _save_voice(name, gender, audio, transcript, source="recording",
                       language=language, original=file.filename or "")


class Design(BaseModel):
    description: str = Field(min_length=3, max_length=500)
    text: str = Field(min_length=3, max_length=400)
    language: str = "english"
    # What the voice is kept as speaking (pt-BR); ``language`` is Qwen's.
    locale: str = ""


@app.post("/voices/design")
def design(body: Design):
    """Read the sample in a voice made up from the description. Not saved as
    a voice yet: each try is a draft, to keep or to try again."""
    language = body.language.lower() if body.language.lower() in LANGUAGES else "auto"
    with _gpu:
        model = _load("design")
        wavs, sr = model.generate_voice_design(
            text=body.text.strip(), instruct=body.description.strip(), language=language
        )
    audio = wavs[0].astype("float32")
    if sr != SAMPLE_RATE:
        import librosa
        audio = librosa.resample(audio, orig_sr=sr, target_sr=SAMPLE_RATE)
    DRAFTS.mkdir(parents=True, exist_ok=True)
    # Drafts are a session's tries; older ones are no longer wanted.
    for old in DRAFTS.glob("*"):
        if time.time() - old.stat().st_mtime > 24 * 3600:
            old.unlink(missing_ok=True)
    draft = uuid.uuid4().hex[:12]
    sf.write(DRAFTS / f"{draft}.wav", audio, SAMPLE_RATE)
    (DRAFTS / f"{draft}.json").write_text(json.dumps({
        "description": body.description.strip(), "text": body.text.strip(),
        "language": _locale(body.locale) or language,
    }, ensure_ascii=False), encoding="utf-8")
    return {"draft": draft, "seconds": round(len(audio) / SAMPLE_RATE, 1)}


def _draft(draft: str) -> Path:
    if not re.fullmatch(r"[0-9a-f]{12}", draft or ""):
        raise HTTPException(400, "not a draft")
    path = DRAFTS / f"{draft}.wav"
    if not path.is_file():
        raise HTTPException(404, "that try is no longer kept; make another")
    return path


@app.get("/voices/design/{draft}")
def draft_audio(draft: str):
    return FileResponse(_draft(draft), media_type="audio/wav")


class Keep(BaseModel):
    name: str
    gender: str = ""


@app.post("/voices/design/{draft}/keep")
def keep_draft(draft: str, body: Keep):
    path = _draft(draft)
    name = _check_new_name(body.name, body.gender)
    info = json.loads(path.with_suffix(".json").read_text(encoding="utf-8"))
    audio, _ = sf.read(path, dtype="float32")
    return _save_voice(name, body.gender, audio, info["text"], source="description",
                       description=info["description"], language=info["language"])


@app.delete("/voices/{name}")
def delete_voice(name: str):
    folder = _folder(name)
    _prompts.pop(folder.name, None)
    shutil.rmtree(folder)
    return {"deleted": folder.name}


@app.post("/unload")
def unload():
    with _gpu:
        _unload()
    return {"status": "unloaded"}


@app.post("/shutdown")
def shutdown():
    """Exit, giving the graphics card back entirely. Answered first."""
    threading.Timer(0.3, lambda: os._exit(0)).start()
    return {"status": "stopping"}


def _exit_when_idle(seconds: float) -> None:
    while True:
        time.sleep(5)
        if not _busy and time.monotonic() - _last_request > seconds:
            print(f"no request for {seconds:.0f}s; exiting", flush=True)
            os._exit(0)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=4125)
    parser.add_argument("--idle-exit", type=float, default=180,
                        help="seconds without a request before exiting; 0 never")
    args = parser.parse_args()
    VOICES.mkdir(parents=True, exist_ok=True)
    if args.idle_exit > 0:
        threading.Thread(target=_exit_when_idle, args=(args.idle_exit,), daemon=True).start()
    uvicorn.run(app, host=args.host, port=args.port, log_level="warning")
