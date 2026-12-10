"""The same video again in another language.

Why
---
A finished video in Portuguese is most of the way to the same video in
English: the pictures, their order, the music and every effect stay. What
changes is what is said and what is written - the narration, the title, the
cards, the figures, the text for YouTube. Until now that meant starting a new
video and drawing every picture again.

What it makes
-------------
A video of its own in the library, made from this one:

* the same pictures, clips, effects, music and sounds, copied (nothing is
  drawn again);
* the narration in that language: a recording the user already has, uploaded
  here, said in their own words;
* each picture held for as long as *its* words take in the new recording;
* the title, the title cards, the stats and the timeline strip translated
  (as soon as the language is chosen) and put back on the words they were on;
* the YouTube title, description, tags and the words on the thumbnail;
* subtitles only when asked for, from a text the user gives or a translation
  of the script; without them the new video shows none.

It is an ordinary video from then on: anything can still be changed in the
editor, and it is rendered with the same button.

How the pictures find their words again
---------------------------------------
Nothing in a video is kept as "sentence 12": pictures have lengths, and
direction is tied to words of the narration. So both recordings are laid side
by side. Each sentence of the script has a start and an end in the original
recording (from its subtitle timing). The speech model listens to the new
one and writes down what it says, cut into pieces where the speaker stops;
the language model then says in which piece each original sentence begins -
a recording made elsewhere says the same things in the same order, but not
in the words of any translation made here, so the words cannot be matched
one by one. That gives a map from a moment of the original to the moment the
same thing is being said in the translation, and everything timed is carried
through it: where each picture changes, where the title appears, where the
music drops out.

Where it is kept
----------------
The translation is a draft in ``languages/<code>.json`` in the folder of the
video it was made from, with the uploaded recording beside it, so it can be
left and come back to. It is kept by the words translated, not by position:
when the script is edited later, only the sentences that are new need
translating. The video that is made says in its manifest which video and
language it came from (``language_version``).
"""

from __future__ import annotations

import bisect
import copy
import json
import os
import re
import shutil
import threading
import time
import uuid
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

from loguru import logger

from app.config import config
from app.services import direction_preview, finishing, llm, new_video, qwen3_tts, recording
from app.services import scene_editor, scene_manifest, scene_plan, timeline
from app.services import voice as voice_service
from app.services.utils import ass_subtitles
from app.utils import utils
from app.utils.subtitle_reader import moviepy_subtitles
from app.utils.subtitle_writer import write_subtitle_file

#: The folder, inside a video's own, that holds its translations.
FOLDER = "languages"
#: What the manifest of a video made here says about where it came from.
KEY = "language_version"
#: The voice (and speed) that recorded a version's narration here, when one did.
RECORDED_WITH = "recorded_with"
#: Under this share of the translated script's words heard in the recording,
#: it is not a recording of that script, and nothing can be timed to it.
HEARD_TOO_LITTLE = 0.35

# What is not carried into the new video: the old narration and everything
# timed to it, what was rendered, and work files that are made again.
_LEFT_BEHIND = (
    "script.json", "edit-history.json", "subtitle.srt", "spoken-words.json",
    "direction.json", "title-cards.json", "narration-pauses.json",
    "script.before-direction.json",
)
_LEFT_BEHIND_FOLDERS = (FOLDER, "narration-cuts", "wan-work", timeline.HELD_DIR)
_LEFT_BEHIND_NAMES = re.compile(
    r"^(?:final-|combined-|custom-audio\.|audio\.|\.)|\.before-|^before-|"
    r"-bgm-\d+\.|\.part$|\.tmp$")

Report = Callable[[str, float], None]
Timed = Tuple[float, float, str]


class LanguageError(scene_editor.SceneError):
    """This cannot be translated or made. Says why."""


# ---------------------------------------------------------------------------
# Languages
# ---------------------------------------------------------------------------

def language_name(code: Any) -> str:
    return voice_service.LANGUAGE_NAMES.get(str(code or "").strip().lower(), "")


#: The language as the model is asked to write it, where the name alone
#: leaves it to choose: "Portuguese" came back as Portugal's.
_TRANSLATED_AS = {"pt": "Brazilian Portuguese (pt-BR)"}


def translated_as(code: Any) -> str:
    """What the model is asked to translate into: ``Brazilian Portuguese
    (pt-BR)`` for ``pt``, else the language's name."""
    code = str(code or "").strip().lower()
    return _TRANSLATED_AS.get(code) or language_name(code)


def _language(code: Any) -> str:
    known = str(code or "").strip().lower()
    if not language_name(known):
        raise LanguageError(
            f"{code!r} is not a language this knows; choose one from the list")
    return known


def languages() -> List[dict]:
    """Every language a version can be made in, by name."""
    return sorted(
        ({"code": code, "name": name}
         for code, name in voice_service.LANGUAGE_NAMES.items()),
        key=lambda row: row["name"])


#: How a language is written in a video's ``video_language``, which the
#: new-video form fills with a region (``en-US``). The others go as they are.
_LOCALES = {
    "pt": "pt-BR", "en": "en-US", "es": "es-ES", "fr": "fr-FR", "de": "de-DE",
    "it": "it-IT", "ru": "ru-RU", "tr": "tr-TR", "vi": "vi-VN", "id": "id-ID",
    "zh": "zh-CN", "ca": "ca-ES", "th": "th-TH",
}


def _locale(code: str) -> str:
    return _LOCALES.get(code, code)


def source_language(task_id: str) -> str:
    """The language the video is in, as a code of :func:`languages`; ``""``
    when it was left to be detected (``video_language`` empty)."""
    params = scene_manifest.load_raw(task_id).get("params")
    written = str((params or {}).get("video_language") or "").strip().lower()
    code = written.split("-")[0].split("_")[0]
    return code if language_name(code) else ""


def set_source_language(task_id: str, code: Any) -> dict:
    """Say which language the video is in: kept in its ``video_language``,
    which a video made before the language was asked for does not have."""
    code = _language(code)
    with scene_editor._editing(task_id):
        scene_editor._patch_params(task_id, video_language=_locale(code))
    return describe(task_id)


# ---------------------------------------------------------------------------
# What the video says and shows
# ---------------------------------------------------------------------------

_SENTENCE_BREAK = re.compile(
    r"(?:[.!?…]+[\"'”’»)]*\s+|[。！？]+[”’」』）]*\s*)")


def _said(text: Any) -> str:
    """The letters and figures of what is spoken, without recording marks."""
    return utils.spoken_key(utils.remove_pause_tags(str(text or "")))


def _has_words(text: Any) -> bool:
    """Whether there is anything in it to translate: a figure alone is not."""
    return bool(re.search(r"[^\W\d_]", utils.remove_pause_tags(str(text or ""))))


def sentences_of(script: Any) -> List[List[str]]:
    """The script as its lines, each as its sentences. A recording mark
    standing alone (``[pause: 2s]``) stays with the sentence before it."""
    lines: List[List[str]] = []
    for line in str(script or "").splitlines():
        line = " ".join(line.split())
        if not line:
            continue
        parts: List[str] = []
        last = 0
        for found in _SENTENCE_BREAK.finditer(line):
            parts.append(line[last:found.end()].strip())
            last = found.end()
        parts.append(line[last:].strip())
        sentences: List[str] = []
        for part in parts:
            # A mark that follows a sentence is cut off with the next one.
            while sentences:
                mark = utils.PAUSE_TAG_PATTERN.match(part)
                if not mark:
                    break
                sentences[-1] = f"{sentences[-1]} {mark.group(0)}"
                part = part[mark.end():].strip()
            if not part:
                continue
            if sentences and not _said(part):
                sentences[-1] = f"{sentences[-1]} {part}"
            else:
                sentences.append(part)
        if sentences:
            lines.append(sentences)
    return lines


def _script(task_id: str) -> str:
    script = str(scene_manifest.load(task_id).get("script") or "").strip()
    return script or scene_editor.narration_script(task_id)


def _read_json(path: str) -> Any:
    try:
        with open(path, encoding="utf-8") as handle:
            return json.load(handle)
    except (OSError, ValueError):
        return None


def _write_json(path: str, data: Any) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    partial = f"{path}.{os.getpid()}.{threading.get_ident()}.part"
    with open(partial, "w", encoding="utf-8") as handle:
        json.dump(data, handle, ensure_ascii=False, indent=2)
    # On Windows a file cannot be replaced at the moment somebody is reading
    # it, and the editor reads a draft while it is being translated.
    for attempt in range(20):
        try:
            os.replace(partial, path)
            return
        except PermissionError:
            if attempt == 19:
                raise
            time.sleep(0.05)


def _plan_of(payload: dict) -> List[dict]:
    plan = (payload.get("params") or {}).get("scene_plan")
    if isinstance(plan, str):
        try:
            plan = json.loads(plan)
        except ValueError:
            plan = None
    return [scene for scene in plan or [] if isinstance(scene, dict)]


def _written(task_id: str) -> List[Tuple[str, str, int]]:
    """Everything written on the video or beside it, as ``(what it is, the
    words, the most characters it may have)``. Each wording once.

    Read from every place it can be kept - the scene plan, the direction and
    the cards made by hand, the YouTube details - without asking which of
    them the render would use: a wording translated and not needed costs
    nothing, one needed and not translated stays in the wrong language.
    """
    payload = scene_manifest.load_raw(task_id)
    task_dir = utils.task_dir(task_id)
    params = payload.get("params") if isinstance(payload.get("params"), dict) else {}
    found: List[Tuple[str, str, int]] = []

    def one(what: str, text: Any, most: int = 0) -> None:
        text = str(text or "").strip()
        if text and _has_words(text) and all(text != had for _, had, _ in found):
            found.append((what, text, most))

    one("The video's name", params.get("video_subject"))
    limits = {
        ("title", "text"): ("Title", scene_plan._CARD_TITLE_CHARS),
        ("title", "tagline"): ("Title, second line", scene_plan._CARD_SUBTITLE_CHARS),
        ("card", "title"): ("Title card", scene_plan._CARD_TITLE_CHARS),
        ("card", "subtitle"): ("Title card, second line", scene_plan._CARD_SUBTITLE_CHARS),
        ("stat", "figure"): ("Stat", scene_plan._STAT_FIGURE_CHARS),
        ("stat", "caption"): ("Stat, caption", scene_plan._STAT_CAPTION_CHARS),
        ("timeline", "date"): ("Timeline, date", scene_plan._TIMELINE_DATE_CHARS),
        ("timeline", "label"): ("Timeline, event", scene_plan._TIMELINE_LABEL_CHARS),
    }
    for entry in finishing.hand_entries(task_dir) or []:
        for field in ("text", "tagline", "figure", "caption"):
            what = limits.get((str(entry.get("kind")), field))
            if what:
                one(what[0], entry.get(field), what[1])
    for card in _read_json(os.path.join(task_dir, finishing._TITLE_CARDS_FILE)) or []:
        if isinstance(card, dict):
            one(*_limit(limits, "card", "title", card.get("title")))
            one(*_limit(limits, "card", "subtitle", card.get("subtitle")))
    for scene in _plan_of(payload):
        wanted = scene.get("direction") if isinstance(scene.get("direction"), dict) else {}
        for (kind, field), (what, most) in limits.items():
            if isinstance(wanted.get(kind), dict):
                one(what, wanted[kind].get(field), most)
    publish = payload.get("publish") if isinstance(payload.get("publish"), dict) else {}
    one("YouTube title", publish.get("title"))
    one("YouTube description", publish.get("description"))
    for tag in publish.get("tags") or []:
        one("YouTube tag", tag)
    words = publish.get("thumbnail_text")
    if isinstance(words, dict):
        one("Words on the thumbnail", words.get("text"))
    return found


def _limit(limits: dict, kind: str, field: str, text: Any) -> Tuple[str, Any, int]:
    what, most = limits[(kind, field)]
    return what, text, most


# ---------------------------------------------------------------------------
# The draft of a translation
# ---------------------------------------------------------------------------

def _folder(task_id: str) -> str:
    return os.path.join(utils.task_dir(task_id), FOLDER)


def _draft_file(task_id: str, language: str) -> str:
    return os.path.join(_folder(task_id), f"{language}.json")


def _draft(task_id: str, language: str) -> dict:
    saved = _read_json(_draft_file(task_id, language))
    saved = saved if isinstance(saved, dict) else {}
    return {
        "language": language,
        "lines": dict(saved.get("lines") or {}),
        "texts": dict(saved.get("texts") or {}),
        "audio": saved.get("audio") if isinstance(saved.get("audio"), dict) else None,
        "version": str(saved.get("version") or ""),
        # Subtitles are off unless asked for; their text is what the user
        # wrote or pasted, or else the translation of the script.
        "subtitles": bool(saved.get("subtitles")),
        "subtitle_text": str(saved.get("subtitle_text") or "").strip(),
        # What a voice recorded here reads: the user's own text, written or
        # pasted whole, or else the translation of the script.
        "narration_text": str(saved.get("narration_text") or "").strip(),
    }


def _translated(draft: dict, kind: str, text: str) -> str:
    """The translation kept for ``text``; what has no words is itself."""
    if not _has_words(text):
        return text
    return str(draft[kind].get(text) or "").strip()


def _audio_of(task_id: str, draft: dict) -> str:
    """The recording uploaded for this draft, or ``""``."""
    name = os.path.basename(str((draft.get("audio") or {}).get("file") or ""))
    path = os.path.join(_folder(task_id), name) if name else ""
    return path if path and os.path.isfile(path) else ""


def _exists(task_id: str) -> bool:
    return bool(task_id) and os.path.isfile(
        os.path.join(utils.task_dir(), task_id, "script.json"))


def translated_script(task_id: str, language: str, draft: Optional[dict] = None) -> str:
    """The whole script in ``language``, line for line as the original is
    written; ``""`` while a sentence of it is not translated yet."""
    draft = draft or _draft(task_id, language)
    lines = []
    for sentences in sentences_of(_script(task_id)):
        said = [_translated(draft, "lines", sentence) for sentence in sentences]
        if not all(said):
            return ""
        lines.append(" ".join(said))
    return "\n".join(lines)


def narration_text(task_id: str, language: str, draft: Optional[dict] = None) -> str:
    """What a voice recorded here reads: the user's own text, or the
    translated script (``""`` while it is not all translated)."""
    draft = draft or _draft(task_id, language)
    return draft["narration_text"] or translated_script(task_id, language, draft)


def _subtitle_text(task_id: str, language: str, kept: dict) -> str:
    """The text the subtitles show: the user's, or what is read."""
    return kept["subtitle_text"] or narration_text(task_id, language, kept)


def draft(task_id: str, language: Any) -> dict:
    """The translation into ``language`` as the editor shows it: every
    wording of the video as it is now, each with what it is translated to
    (``""`` when it is not yet), and the sentences of the script likewise.

    ``missing`` counts only the wordings: they are what the new video needs.
    The script is needed only for subtitles, and only when no text for them
    is given (``lines_missing``)."""
    language = _language(language)
    kept = _draft(task_id, language)
    lines = [
        {"from": sentence, "to": _translated(kept, "lines", sentence)}
        for sentences in sentences_of(_script(task_id)) for sentence in sentences
        if _has_words(sentence)
    ]
    texts = [
        {"what": what, "from": text, "to": _translated(kept, "texts", text), "most": most}
        for what, text, most in _written(task_id)
    ]
    audio = kept["audio"] if _audio_of(task_id, kept) else None
    return {
        "language": language,
        "name": language_name(language),
        "source": source_language(task_id),
        "lines": lines,
        "texts": texts,
        "missing": sum(1 for row in texts if not row["to"]),
        "lines_missing": sum(1 for row in lines if not row["to"]),
        "script": translated_script(task_id, language, kept),
        "subtitles": kept["subtitles"],
        "subtitle_text": kept["subtitle_text"],
        "narration_text": kept["narration_text"],
        "audio": audio and {"name": audio.get("name") or "", "seconds": audio.get("seconds") or 0,
                            "voice": audio.get("voice") or ""},
        "version": kept["version"] if _exists(kept["version"]) else "",
    }


def describe(task_id: str) -> dict:
    """What the editor's Languages panel opens on: the languages there are,
    the translations this video has, the video this one was made from, and
    what is being made right now."""
    versions = []
    try:
        names = sorted(os.listdir(_folder(task_id)))
    except OSError:
        names = []
    for name in names:
        code, extension = os.path.splitext(name)
        if extension != ".json" or not language_name(code):
            continue
        kept = _draft(task_id, code)
        versions.append({
            "language": code,
            "name": language_name(code),
            "task_id": kept["version"] if _exists(kept["version"]) else "",
            "audio": bool(_audio_of(task_id, kept)),
        })
    made_from = scene_manifest.load_raw(task_id).get(KEY)
    origin = None
    if isinstance(made_from, dict) and made_from.get("of"):
        origin = {
            "task_id": str(made_from["of"]) if _exists(str(made_from["of"])) else "",
            "language": str(made_from.get("language") or ""),
            "name": language_name(made_from.get("language")),
        }
    source = source_language(task_id)
    return {
        "task_id": task_id,
        "languages": languages(),
        "source": {"code": source, "name": language_name(source)},
        "versions": versions,
        "of": origin,
        "job": job(task_id),
    }


def save(task_id: str, language: Any, lines: Any = None, texts: Any = None,
         *, subtitles: Optional[bool] = None, subtitle_text: Optional[str] = None,
         narration_text: Optional[str] = None) -> dict:
    """Keep translations corrected by hand: ``[{"from", "to"}]`` for the
    sentences and for the wordings. Only the ones given are changed. Also
    whether the new video has subtitles, and their text, and the text a
    voice recorded here reads (empty: the translated script)."""
    language = _language(language)
    with scene_editor._editing(task_id):
        kept = _draft(task_id, language)
        if narration_text is not None:
            text = str(narration_text).strip()
            # The translated script given back as it is: not a text of one's own.
            kept["narration_text"] = (
                "" if text == translated_script(task_id, language, {**kept, "narration_text": ""})
                else text)
        if subtitles is not None:
            kept["subtitles"] = bool(subtitles)
        if subtitle_text is not None:
            kept["subtitle_text"] = str(subtitle_text).strip()
        for kind, rows in (("lines", lines), ("texts", texts)):
            for row in rows or []:
                if not isinstance(row, dict) or not str(row.get("from") or "").strip():
                    continue
                source = str(row["from"]).strip()
                wording = str(row.get("to") or "").strip()
                if kind == "lines":
                    wording = " ".join(wording.split())
                if wording:
                    kept[kind][source] = wording
                else:
                    kept[kind].pop(source, None)
        _write_json(_draft_file(task_id, language), kept)
    return draft(task_id, language)


def keep_audio(task_id: str, language: Any, token: Any, name: Any = "") -> dict:
    """Take the recording that was just uploaded (``new_video.stage_audio``)
    as this language's narration."""
    language = _language(language)
    try:
        staged = new_video.staged_audio(str(token or ""))
    except new_video.NewVideoError as exc:
        raise LanguageError(str(exc)) from None
    try:
        seconds = float(voice_service.get_audio_duration(staged) or 0.0)
    except Exception:
        seconds = 0.0
    if seconds <= 0:
        raise LanguageError("that file has no sound in it that can be read")
    _keep_recording(task_id, language, staged, os.path.basename(str(name or "")), seconds)
    try:
        os.remove(staged)
    except OSError:
        pass
    return draft(task_id, language)


def _keep_recording(task_id: str, language: str, path: str, name: str,
                    seconds: float, voice: str = "", rate: float = 1.0) -> None:
    """``path`` copied in as this language's narration, over the one before.
    ``voice`` and ``rate``: what recorded it, when it was recorded here."""
    with scene_editor._editing(task_id):
        kept = _draft(task_id, language)
        old = _audio_of(task_id, kept)
        target = os.path.join(
            _folder(task_id), f"{language}{os.path.splitext(path)[1].lower()}")
        os.makedirs(_folder(task_id), exist_ok=True)
        if old and old != target:
            os.remove(old)
        shutil.copyfile(path, target)
        kept["audio"] = {
            "file": os.path.basename(target),
            "name": name or os.path.basename(target),
            "seconds": round(seconds, 3),
        }
        if voice:
            kept["audio"]["voice"] = voice
            kept["audio"]["rate"] = round(float(rate or 1.0), 3)
        _write_json(_draft_file(task_id, language), kept)


def recorded_with(payload: dict) -> Optional[dict]:
    """The voice that recorded this video's narration here, a language
    version: ``{"voice", "rate"}``, or ``None`` when it was a file of the
    user's own. A version made before this was kept is looked up in the
    translation it was made from."""
    said = payload.get(RECORDED_WITH)
    if isinstance(said, dict) and said.get("voice"):
        return {"voice": str(said["voice"]), "rate": float(said.get("rate") or 1.0)}
    made = payload.get(KEY)
    if not isinstance(made, dict) or not made.get("of") or not made.get("language"):
        return None
    try:
        audio = _draft(str(made["of"]), _language(made["language"])).get("audio") or {}
    except Exception:  # noqa: BLE001 - the source may be gone: no voice then
        return None
    if not audio.get("voice"):
        return None
    return {"voice": str(audio["voice"]), "rate": float(audio.get("rate") or 1.0)}


#: Roughly how long the narrators take, per second of speech said: Qwen3-TTS
#: on this computer's card is about three times slower than the speech.
_NARRATION_PACE = 3.5
#: Characters of a script said in a second, to guess the narration's length.
_CHARACTERS_A_SECOND = 15.0


def _voice_label(voice_name: str) -> str:
    return qwen3_tts.server_voice(voice_name) or voice_name


def _can_narrate(task_id: str, language: str, voice_name: str) -> None:
    if not qwen3_tts.is_voice(voice_name):
        raise LanguageError("choose one of the Qwen3-TTS voices to record it with")
    if not qwen3_tts.speaks(language):
        raise LanguageError(
            f"Qwen3-TTS does not speak {language_name(language)}; upload a "
            "recording instead")
    if not _script(task_id).strip():
        raise LanguageError("this video has no script to record")


def narrate(task_id: str, language: Any, voice_name: Any, *,
            report: Optional[Report] = None, rate: Optional[float] = None) -> dict:
    """Record the narration text (the user's own, or else the translated
    script) in ``voice_name`` and keep it as this language's narration, as
    if it had been uploaded. The script is translated first where it is not
    yet; the subtitles, if wanted, are then exactly what is said."""
    language = _language(language)
    voice_name = str(voice_name or "").strip()
    report = report or (lambda step, share: None)
    _can_narrate(task_id, language, voice_name)
    name = language_name(language)
    if not narration_text(task_id, language):
        translate(task_id, language,
                  lambda step, share: report(step, 0.15 * share), script=True)
    text = narration_text(task_id, language)
    if not text:
        raise LanguageError(
            f"some sentences of the script could not be translated into {name}; "
            "translate the script and fill them in, then record it")
    # The video's own voice_rate belongs to its narrator (0.8 for a Kokoro
    # voice slows it to sound calm): a cloned voice already speaks at the pace
    # of its recording, and slowed again it drags.
    try:
        rate = max(0.5, min(2.0, float(rate or 1.0)))
    except (TypeError, ValueError):
        rate = 1.0
    label = _voice_label(voice_name)

    # The narrator says nothing about how far it is: the bar moves on a
    # guess from the script's length, and stops short of the end.
    expected = max(30.0, len(text) / _CHARACTERS_A_SECOND * _NARRATION_PACE)
    step = (f"Recording the {name} narration with {label} "
            f"(about {max(1, round(expected / 60))} min)")
    started = time.monotonic()
    done = threading.Event()

    def guess() -> None:
        while not done.wait(2.0):
            report(step, 0.15 + 0.8 * min(0.98, (time.monotonic() - started) / expected))

    report(step, 0.15)
    os.makedirs(_folder(task_id), exist_ok=True)
    path = os.path.join(_folder(task_id), f".recording-{language}-{uuid.uuid4().hex[:8]}.mp3")
    ticker = threading.Thread(target=guess, daemon=True)
    try:
        # The narrator needs the graphics card: not while a video is made.
        with config.try_runtime_config_lock() as free:
            if not free:
                raise LanguageError("a video is being made right now; record the "
                                    "narration when it has finished")
            ticker.start()
            try:
                made = voice_service.tts(text=text, voice_name=voice_name,
                                         voice_rate=float(rate), voice_file=path)
            except Exception as exc:
                raise LanguageError(f"{label} could not record it: {exc}") from exc
        if not made or not os.path.isfile(path):
            raise LanguageError(f"{label} did not return any sound")
        seconds = float(voice_service.get_audio_duration(path) or 0.0)
        if seconds <= 0:
            raise LanguageError(f"{label} did not return any sound")
        report("Keeping the recording", 0.98)
        _keep_recording(task_id, language, path, f"Recorded with {label}", seconds,
                        voice=voice_name, rate=rate)
    finally:
        done.set()
        try:
            os.remove(path)
        except OSError:
            pass
    return draft(task_id, language)


def forget(task_id: str, language: Any) -> dict:
    """Throw a translation away, with its recording. A video already made
    from it is a video of its own and stays."""
    language = _language(language)
    with scene_editor._editing(task_id):
        kept = _draft(task_id, language)
        for path in (_audio_of(task_id, kept), _draft_file(task_id, language)):
            if path and os.path.isfile(path):
                os.remove(path)
    return describe(task_id)


# ---------------------------------------------------------------------------
# Translating
# ---------------------------------------------------------------------------

def _translate_blocks(texts: List[str], limits: List[int], language: str,
                      subject: str, progress) -> List[str]:
    """Wordings translated. One of several lines (a description) is asked
    line by line and put back together, so that its line breaks stay."""
    pieces: List[str] = []
    most: List[int] = []
    for text, limit in zip(texts, limits):
        for line in text.split("\n"):
            if _has_words(line):
                pieces.append(line.strip())
                most.append(limit if "\n" not in text else 0)
    answers = iter(llm.translate_lines(
        pieces, translated_as(language), subject=subject,
        what="words shown on screen (titles, captions, figures) and its text for YouTube",
        limits=most, progress=progress))
    translated = []
    for text in texts:
        lines = [next(answers) if _has_words(line) else line for line in text.split("\n")]
        translated.append("" if any(not line and _has_words(old) for line, old in zip(
            lines, text.split("\n"))) else "\n".join(lines))
    return translated


def translate(task_id: str, language: Any, report: Optional[Report] = None,
              *, again: bool = False, script: bool = False,
              texts: bool = True) -> dict:
    """Have the model translate what is not translated yet: everything
    written on the video and for YouTube, and with ``script`` the sentences
    of the script before it (wanted only for subtitles or for a narration
    recorded here). With ``again``, all of it, over what is there. Without
    ``texts`` the written words are left as they are (only the script).
    Kept as it goes."""
    language = _language(language)
    report = report or (lambda step, share: None)
    kept = _draft(task_id, language)
    if again:
        if texts:
            kept["texts"] = {}
        if script:
            # Translated again, the script is what is read: one's own text goes.
            kept["lines"] = {}
            kept["narration_text"] = ""
    payload = scene_manifest.load_raw(task_id)
    subject = str((payload.get("params") or {}).get("video_subject") or "")
    sentences = [
        sentence for group in sentences_of(_script(task_id)) for sentence in group
        if _has_words(sentence)]
    if script and not sentences:
        raise LanguageError("this video has no script to translate")
    wanted = [at for at, sentence in enumerate(sentences)
              if script and not _translated(kept, "lines", sentence)]
    name = language_name(language)
    target = translated_as(language)
    try:
        if wanted:
            report(f"Translating the script into {name}", 0.0)
            # A whole stretch goes when most of it is wanted, so that each
            # sentence is translated knowing what is around it; a few new
            # sentences in a script already translated go alone.
            first, last = wanted[0], wanted[-1]
            asked = (list(range(first, last + 1))
                     if last + 1 - first <= 2 * len(wanted) else wanted)
            answers = llm.translate_lines(
                [sentences[at] for at in asked], target, subject=subject,
                progress=lambda share: report(
                    f"Translating the script into {name}", 0.8 * share))
            for at, answer in zip(asked, answers):
                if answer and at in wanted:
                    kept["lines"][sentences[at]] = answer
            _write_json(_draft_file(task_id, language), kept)
        written = [(what, text, most) for what, text, most in _written(task_id)
                   if texts and not _translated(kept, "texts", text)]
        if written:
            begin = 0.8 if wanted else 0.0
            report("Translating the titles and the text for YouTube", begin)
            answers = _translate_blocks(
                [text for _, text, _ in written], [most for _, _, most in written],
                language, subject,
                lambda share: report(
                    "Translating the titles and the text for YouTube",
                    begin + (1 - begin) * share))
            for (_, text, _), answer in zip(written, answers):
                if answer:
                    kept["texts"][text] = answer
            _write_json(_draft_file(task_id, language), kept)
    except llm.TermGenerationError as exc:
        raise LanguageError(f"the language model did not translate it: {exc}") from exc
    return draft(task_id, language)


# ---------------------------------------------------------------------------
# From a moment of the original to the same moment of the translation
# ---------------------------------------------------------------------------

def time_map(pairs: Sequence[Tuple[float, float]], length: float,
             new_length: float) -> Callable[[float], float]:
    """A function from seconds of the original recording to seconds of the
    new one, through ``pairs`` of moments known to be the same (the start
    and the end of each sentence). Between two it goes evenly; it never goes
    backwards. Past the end of the original it goes on at the same speed."""
    known: List[Tuple[float, float]] = [(0.0, 0.0)]
    for old, new in sorted([*pairs, (float(length), float(new_length))]):
        if old <= known[-1][0] + 1e-3:
            continue
        known.append((float(old), max(float(new), known[-1][1])))
    olds = [old for old, _ in known]

    def mapped(moment: Any) -> float:
        moment = max(0.0, float(moment))
        at = bisect.bisect_right(olds, moment)
        if at >= len(known):
            return known[-1][1] + (moment - known[-1][0])
        (old_a, new_a), (old_b, new_b) = known[at - 1], known[at]
        return new_a + (new_b - new_a) * (moment - old_a) / (old_b - old_a)

    return mapped


def timed_sentences(
    sentences: Sequence[str], spoken: Sequence[Timed], length: float,
) -> Tuple[List[List[Timed]], float]:
    """Each sentence as its subtitle lines with their times in a recording,
    and the share of the words that were heard in it."""
    pieces = [recording.lines_of(sentence) for sentence in sentences]
    flat = [piece for group in pieces for piece in group]
    if not flat:
        return [[] for _ in sentences], 0.0
    timed, share = recording.timed_lines(flat, spoken, length)
    grouped, at = [], 0
    for group in pieces:
        grouped.append(list(timed[at: at + len(group)]))
        at += len(group)
    return grouped, share


_ENDS_SENTENCE = re.compile(r"[.!?…。！？][\"'”’»)]*$")
_ENDS_PHRASE = re.compile(r"[,;:.!?…。！？，；：][\"'”’»)]*$")
#: A stop at least this long between two words ends a piece of a recording.
PAUSE = 0.4


def pieces_of(heard: Sequence[Timed], *, most_words: int = 40,
              at_commas: bool = False) -> List[Timed]:
    """What was heard in a recording as ``(start, end, text)`` pieces, each
    ended where a sentence ends (with ``at_commas``, where a phrase ends),
    where the speaker stops, or after ``most_words``."""
    ends = _ENDS_PHRASE if at_commas else _ENDS_SENTENCE
    pieces: List[Timed] = []
    words: List[Timed] = []

    def close() -> None:
        if words:
            pieces.append((words[0][0], words[-1][1], " ".join(w for _, _, w in words)))
            words.clear()

    for start, end, text in heard:
        text = " ".join(str(text or "").split())
        if not text:
            continue
        if words and float(start) - words[-1][1] >= PAUSE:
            close()
        words.append((float(start), float(end), text))
        if ends.search(text) or len(words) >= most_words:
            close()
    close()
    return pieces


def heard_sentences(places: Sequence[Optional[int]],
                    pieces: Sequence[Timed]) -> List[List[Timed]]:
    """Each sentence of the script as the pieces of the new recording it is
    said in: from the piece it begins in (``places``) to the one the next
    sentence begins in. A sentence that begins in the same piece as the one
    before it (the translation joined them) or was not placed has none."""
    timed: List[List[Timed]] = []
    last: Optional[int] = None
    for at, piece in enumerate(places):
        if piece is None or piece == last:
            timed.append([])
            continue
        following = next(
            (later for later in places[at + 1:] if later is not None and later > piece),
            len(pieces))
        timed.append(list(pieces[piece:following]))
        last = piece
    return timed


def _same_moments(old: Sequence[Sequence[Timed]],
                  new: Sequence[Sequence[Timed]]) -> List[Tuple[float, float]]:
    """Moments that are the same in both recordings: the start and the end
    of each sentence, and of each of its parts when both have as many."""
    pairs: List[Tuple[float, float]] = []
    for before, after in zip(old, new):
        if not before or not after:
            continue
        if len(before) == len(after):
            for (start, end, _), (new_start, new_end, _) in zip(before, after):
                pairs += [(start, new_start), (end, new_end)]
        else:
            pairs += [(before[0][0], after[0][0]), (before[-1][1], after[-1][1])]
    return pairs


# ---------------------------------------------------------------------------
# Making the video
# ---------------------------------------------------------------------------

def _carried(name: str) -> bool:
    return name not in _LEFT_BEHIND and not _LEFT_BEHIND_NAMES.search(name)


def _copy_files(source: str, target: str, report: Report,
                also_left: Sequence[str] = ()) -> None:
    names = [name for name in sorted(os.listdir(source))
             if _carried(name) and name not in also_left
             and not (os.path.isdir(os.path.join(source, name))
                      and name in _LEFT_BEHIND_FOLDERS)]
    for done, name in enumerate(names):
        path = os.path.join(source, name)
        if os.path.isdir(path):
            shutil.copytree(path, os.path.join(target, name))
        else:
            shutil.copy2(path, os.path.join(target, name))
        if done % 20 == 0:
            report("Copying the pictures", 0.05 + 0.25 * done / max(1, len(names)))


def _words_of(params, subtitle: str, audio: str, folder: str) -> List[ass_subtitles.Word]:
    """The narration's words with their times, as the render will have them."""
    try:
        return list(finishing.narration_words(
            params, subtitle, audio, folder, precise=True)[1])
    except finishing.FinishError as exc:
        logger.warning(f"the words are timed from the subtitle estimates: {exc}")
        return list(ass_subtitles.words_from_cues(moviepy_subtitles(subtitle)))


def _word_at(words: Sequence[ass_subtitles.Word], moment: float) -> Optional[int]:
    """The word being said at ``moment``, or the next one to be said."""
    for at, word in enumerate(words):
        if float(word.end) > moment and ass_subtitles._key(word.text):
            return at
    return None


def _card_phrase(words: Sequence[ass_subtitles.Word], moment: float) -> Optional[str]:
    """Words to tie a card to at ``moment``: a card starts on its phrase, so
    when the words there are said the same way earlier, the next few are
    tried."""
    at = _word_at(words, moment)
    tried = 0
    while at is not None and at < len(words) and tried < 6:
        if ass_subtitles._key(words[at].text):
            phrase = finishing.phrase_at(words, at)
            if phrase is not None:
                return phrase
            tried += 1
        at += 1
    return None


def _moved_direction(
    entries: Sequence[dict], old_words: Sequence[ass_subtitles.Word],
    new_words: Sequence[ass_subtitles.Word], mapped: Callable[[float], float],
    say: Callable[[str], str],
) -> Tuple[List[dict], int]:
    """The direction made by hand, each piece on the moment of the new
    recording that its own moment maps to, its words translated. Also how
    many could not be placed."""
    moved, lost = [], 0
    for entry, start, end in finishing.placed_entries(entries, old_words):
        if start is None:
            lost += 1
            continue
        kind = str(entry.get("kind") or "")
        new_start = mapped(start)
        tied = finishing.anchor(new_words, new_start)
        if tied is None:
            lost += 1
            continue
        placed = {key: value for key, value in entry.items()
                  if key not in ("phrase", "offset", "until", "until_offset")}
        placed["phrase"], placed["offset"] = tied
        if end is not None:
            # Something read or seen lasts as long as it did; something that
            # covers a stretch of the narration covers the same stretch.
            new_end = (new_start + (end - start) if kind in ("title", "stat", "fx")
                       else max(mapped(end), new_start + 0.5))
            until = finishing.anchor(new_words, new_end)
            if until is None:
                lost += 1
                continue
            placed["until"], placed["until_offset"] = until
        for field in ("text", "tagline", "figure", "caption"):
            if placed.get(field):
                placed[field] = say(str(placed[field]))
        moved.append(placed)
    return moved, lost


def _source_cards(task_dir: str, plan: Sequence[dict],
                  words: Sequence[ass_subtitles.Word], duration: float,
                  ) -> Optional[List[Tuple[float, str, str]]]:
    """The title cards as ``(second, title, subtitle)``: the file's when
    there is one, the scene plan's otherwise. ``None`` when neither says
    (the model is asked at the render, and will be for the new video)."""
    path = os.path.join(task_dir, finishing._TITLE_CARDS_FILE)
    if os.path.isfile(path):
        cards = []
        for entry in _read_json(path) or []:
            if not isinstance(entry, dict):
                continue
            start = ass_subtitles.find_phrase(words, str(entry.get("phrase") or ""))
            if start is not None:
                cards.append((float(start), str(entry.get("title") or ""),
                              str(entry.get("subtitle") or "")))
        return cards
    if scene_plan.directed(plan):
        return list(finishing.direct(plan, words, duration).cards)
    return None


def _moved_plan(
    plan: Sequence[dict], old_words: Sequence[ass_subtitles.Word],
    new_words: Sequence[ass_subtitles.Word], mapped: Callable[[float], float],
    say: Callable[[str], str],
) -> List[dict]:
    """The scene plan for the new video. A plan finds each scene by its
    narration among the spoken words, so each scene's narration becomes the
    words said in the new recording over the same stretch; what it writes on
    the picture is translated."""
    places = ass_subtitles.locate_lines(
        old_words, [str(scene.get("narration") or "") for scene in plan])
    moved = []
    for scene, place in zip(plan, places):
        scene = copy.deepcopy(dict(scene))
        if place is not None:
            start, end = mapped(place[0]) - 0.02, mapped(place[1]) - 0.02
            said = [str(word.text) for word in new_words
                    if start <= float(word.start) < end]
            if said:
                scene["narration"] = " ".join(said)
        wanted = scene.get("direction")
        if isinstance(wanted, dict):
            for kind, fields in (("title", ("text", "tagline")), ("card", ("title", "subtitle")),
                                 ("stat", ("figure", "caption")), ("timeline", ("label",))):
                if isinstance(wanted.get(kind), dict):
                    for field in fields:
                        if wanted[kind].get(field):
                            wanted[kind][field] = say(str(wanted[kind][field]))
            event = wanted.get("timeline")
            if isinstance(event, dict) and event.get("date"):
                # A date is placed on the strip by the year read out of it:
                # translated only when it still reads as the same moment.
                translated = say(str(event["date"]))
                if scene_plan.timeline_when(translated) == scene_plan.timeline_when(
                        event["date"]):
                    event["date"] = translated
        moved.append(scene)
    return moved


def _scenes_for_held_clips(new_id: str, report: Report, notes: List[str]) -> None:
    """Where the new narration outlasts a video clip, an empty scene for the
    rest of it, with the same people (``scene_video.scenes_for_held_clips``).
    A failure here leaves the version as it is, with clips that hold."""
    from app.services import scene_video

    def step(done: int, total: int) -> None:
        report("Adding scenes where the narration outlasts a clip",
               0.98 + 0.02 * done / max(total, 1))

    try:
        added = scene_video.scenes_for_held_clips(new_id, progress=step)
    except Exception as exc:
        logger.warning(f"no scenes added after the held clips of {new_id}: {exc}")
        notes.append(f"Some clips stop on their last frame; no scenes were added "
                     f"after them ({exc}).")
        return
    if added["added"]:
        notes.append(
            f"{len(added['added'])} empty scene(s) were added where the narration "
            "runs past a video clip, with the same people in their prompts; draw "
            "them, then make them video clips.")
    notes.extend(added["notes"])


def make(task_id: str, language: Any, report: Optional[Report] = None) -> dict:
    """Make the video in ``language`` from its translation and its uploaded
    recording. Returns ``{"task_id", "notes"}``: the new video, and what
    should be looked at in it."""
    language = _language(language)
    name = language_name(language)
    report = report or (lambda step, share: None)
    scene_editor._require_idle(task_id)
    kept = _draft(task_id, language)
    manifest = scene_manifest.load(task_id)
    payload = scene_manifest.load_raw(task_id)
    if not manifest["scenes"]:
        raise LanguageError("this video has no scenes yet")
    if manifest["audio_stale"]:
        raise LanguageError(
            "this video's narration no longer matches its script; re-record it "
            "first, so that there is a timing to carry over")
    sentences = [sentence for group in sentences_of(_script(task_id)) for sentence in group
                 if _has_words(sentence)]
    if not sentences:
        raise LanguageError("this video has no script, so its pictures cannot be "
                            "matched to the new narration")
    untranslated = sum(
        1 for _, text, _ in _written(task_id) if not _translated(kept, "texts", text))
    if untranslated:
        raise LanguageError(
            f"{untranslated} title(s) or text(s) for YouTube are not translated into "
            f"{name} yet; translate them first")
    shown = _subtitle_text(task_id, language, kept) if kept["subtitles"] else ""
    if kept["subtitles"] and not shown:
        raise LanguageError(
            "subtitles are asked for but there is no text for them: paste the text "
            "the recording says, or translate the script")
    new_audio = _audio_of(task_id, kept)
    if not new_audio:
        raise LanguageError(f"upload the narration recorded in {name} first")
    audio, subtitle, seconds = direction_preview._files(task_id)
    if not audio or not subtitle:
        raise LanguageError(
            "this video has no narration with its timing, so there is nothing to "
            "say when each picture belongs in the new one")
    params = scene_editor.load_params(task_id)
    source_dir = utils.task_dir(task_id)
    notes: List[str] = []

    def say(text: str) -> str:
        return _translated(kept, "texts", text) or text

    new_id = str(uuid.uuid4())
    staging = os.path.join(utils.storage_dir("language_versions", create=True), new_id)
    target_dir = os.path.join(utils.task_dir(), new_id)
    os.makedirs(staging)
    try:
        report("Reading the original narration", 0.02)
        old_words = _words_of(params, subtitle, audio, source_dir)
        if not old_words:
            raise LanguageError("this video's narration has no words with times")
        windows = scene_editor.planned_windows(task_id, manifest, params)
        if len(windows) != len(manifest["scenes"]):
            raise LanguageError("this video's timeline cannot be worked out")

        _copy_files(source_dir, staging, report,
                    (os.path.basename(audio), os.path.basename(subtitle)))
        placed_audio = os.path.join(
            staging, f"custom-audio{os.path.splitext(new_audio)[1].lower()}")
        shutil.copyfile(new_audio, placed_audio)
        new_seconds = float(voice_service.get_audio_duration(placed_audio) or 0.0)
        if new_seconds <= 0:
            raise LanguageError("the uploaded narration has no sound that can be read")

        report(f"Listening to the {name} narration", 0.32)
        try:
            heard = recording.listen(placed_audio, staging)
        except recording.RecordingError as exc:
            raise LanguageError(str(exc)) from None
        if not heard:
            raise LanguageError("no speech was heard in the uploaded narration")

        report("Finding each sentence in it", 0.75)
        old_timed, _ = timed_sentences(
            sentences, [(word.start, word.end, word.text) for word in old_words], seconds)
        pieces = pieces_of(heard)
        try:
            places = llm.align_sentences(
                sentences, [text for _, _, text in pieces], name,
                progress=lambda share: report(
                    "Finding each sentence in it", 0.75 + 0.1 * share))
        except llm.TermGenerationError as exc:
            logger.warning(f"the sentences were not matched to the recording: {exc}")
            places = [None] * len(sentences)
        placed = sum(1 for place in places if place is not None)
        if not placed:
            notes.append(
                "The sentences could not be matched to the new narration, so the "
                "pictures are spread evenly over it; check them in the editor.")
        elif placed < len(sentences) * 0.8:
            notes.append(
                f"Only {placed} of the {len(sentences)} sentences were found in the new "
                "narration; the pictures between them are spread evenly.")
        new_timed = heard_sentences(places, pieces)
        # Two maps, one for each clock of the original. The direction is
        # placed by the words as the speech model timed them; the pictures
        # are cut on the timeline, which keeps the subtitle file's times.
        # The two drift apart by a sentence in places (seen: 4.5 seconds in
        # a 13-minute video), and a cut moved on the words' clock lands a
        # sentence early or late.
        mapped = time_map(_same_moments(old_timed, new_timed), seconds, new_seconds)
        on_timeline, _ = timed_sentences(
            sentences,
            [(word.start, word.end, word.text) for word in
             ass_subtitles.words_from_cues(moviepy_subtitles(subtitle))],
            seconds)
        cut_at = time_map(_same_moments(on_timeline, new_timed), seconds, new_seconds)

        if shown:
            # The subtitles show the text given, timed by its words in the
            # recording: it has to be what the recording says.
            cues, share = recording.timed_lines(
                recording.lines_of(shown), heard, new_seconds)
            if share < HEARD_TOO_LITTLE:
                raise LanguageError(
                    f"only {share:.0%} of the subtitle text's words were heard in the "
                    "uploaded narration: it is not what the recording says. Paste the "
                    "text it was recorded from, or turn the subtitles off")
            if share < recording.HEARD_ENOUGH:
                notes.append(
                    f"Only {share:.0%} of the subtitle text's words were heard in the "
                    "recording, so some subtitles may be early or late.")
            script = shown
        else:
            # No subtitles are shown, but the words are still kept, timed:
            # the titles, the cards and the sounds are tied to them.
            cues = pieces_of(heard, most_words=10, at_commas=True)
            script = " ".join(text for _, _, text in pieces)
        new_subtitle = os.path.join(staging, "subtitle.srt")
        write_subtitle_file(new_subtitle, "\n".join(
            utils.text_to_srt(number, text, start, end)
            for number, (start, end, text) in enumerate(cues, start=1)) + "\n")

        report("Putting the pictures on their words", 0.86)
        new_payload = json.loads(json.dumps(payload).replace(task_id, new_id))
        new_params = dict(new_payload.get("params") or {})
        edges = [0.0] + [cut_at(window["end"]) for window in windows]
        new_windows = []
        scenes = new_payload.get("scenes") or []
        for scene, start, end in zip(scenes, edges, edges[1:]):
            length = round(max(timeline.MIN_CLIP_DURATION, end - start), 3)
            scene["duration"] = length
            scene.pop("narration_edited", None)
            new_windows.append({"start": round(start, 3), "end": round(start + length, 3)})
        for scene, text in zip(scenes, scene_manifest.distribute_narration(
                new_windows,
                segments=[{"start": start, "end": end, "text": text}
                          for start, end, text in cues],
                lines=[])):
            scene["narration"] = text

        fade_out = finishing.setting("fade_out")
        tail = fade_out if fade_out > 0 else 0.3
        new_words = _words_of(params, new_subtitle, placed_audio, staging)
        plan = _plan_of(payload)
        entries = finishing.hand_entries(source_dir)
        if entries is None and scene_plan.directed(plan):
            entries = finishing.seeded(
                finishing.direct(plan, old_words, seconds + tail), old_words)
        lost = 0
        if entries is not None:
            moved, lost = _moved_direction(entries, old_words, new_words, mapped, say)
            _write_json(os.path.join(staging, finishing._DIRECTION_FILE), moved)
        cards = _source_cards(source_dir, plan, old_words, seconds + tail)
        if cards is not None:
            new_cards = []
            for start, title, subtitle_text in cards:
                phrase = _card_phrase(new_words, mapped(start))
                if phrase is None:
                    lost += 1
                    continue
                new_cards.append({"phrase": phrase, "title": say(title),
                                  "subtitle": say(subtitle_text)})
            _write_json(os.path.join(staging, finishing._TITLE_CARDS_FILE), new_cards)
        if lost:
            notes.append(
                f"{lost} title(s), card(s) or sound(s) could not be put on the new "
                "narration; add them again in the editor.")
        if plan:
            moved_plan = _moved_plan(plan, old_words, new_words, mapped, say)
            new_params["scene_plan"] = (
                json.dumps(moved_plan, ensure_ascii=False)
                if isinstance((payload.get("params") or {}).get("scene_plan"), str)
                else moved_plan)

        final_audio = os.path.join(target_dir, os.path.basename(placed_audio))
        new_params.update(
            video_subject=say(str(new_params.get("video_subject") or "")),
            video_script=script, video_language=_locale(language),
            subtitle_enabled=bool(shown),
            custom_audio_file=final_audio)
        # Recorded here by a voice: that voice is this video's narrator, so a
        # line of it can be recorded again (and the old one's speed, 0.8 for
        # a Kokoro voice, is not carried to it).
        spoken_by = (kept.get("audio") or {}).get("voice") or ""
        if spoken_by:
            new_params.update(voice_name=spoken_by,
                              voice_rate=float((kept["audio"].get("rate")) or 1.0))
            new_payload[RECORDED_WITH] = {"voice": spoken_by,
                                          "rate": new_params["voice_rate"]}
        publish = new_payload.get("publish")
        if isinstance(publish, dict):
            for field in ("title", "description"):
                if publish.get(field):
                    publish[field] = say(str(publish[field]))
            publish["tags"] = [say(str(tag)) for tag in publish.get("tags") or []]
            if isinstance(publish.get("thumbnail_text"), dict) and publish[
                    "thumbnail_text"].get("text"):
                publish["thumbnail_text"]["text"] = say(str(publish["thumbnail_text"]["text"]))
        new_payload.update(
            script=script, scenes=scenes, params=new_params,
            audio_file=final_audio, audio_duration=round(new_seconds, 3),
            subtitle_path=os.path.join(target_dir, "subtitle.srt"),
            audio_stale=False, edit_list=[],
            **{scene_editor._PACED_KEY: True,
               KEY: {"of": task_id, "language": language, "made_at": time.time()}})
        _write_json(os.path.join(staging, "script.json"), new_payload)
        report("Finishing", 0.97)
        os.replace(staging, target_dir)
    except BaseException:
        shutil.rmtree(staging, ignore_errors=True)
        raise

    _recompose_thumbnail(new_id, notes)
    _scenes_for_held_clips(new_id, report, notes)
    with scene_editor._editing(task_id):
        kept = _draft(task_id, language)
        kept["version"] = new_id
        _write_json(_draft_file(task_id, language), kept)
    if os.path.isfile(os.path.join(source_dir, "narration-pauses.json")):
        notes.append(
            "The pauses added to the original narration are not in this one; the "
            "new recording has its own.")
    logger.success(
        f"made the {name} version of {task_id}: {new_id}, "
        f"{len(manifest['scenes'])} scenes over {new_seconds:.1f}s")
    return {"task_id": new_id, "language": language, "name": name, "notes": notes}


def _recompose_thumbnail(task_id: str, notes: List[str]) -> None:
    """The thumbnail carried over still has the old words on it: put the
    translated ones on. Only when it has words and a picture under them."""
    from app.services import publish_metadata

    record = scene_manifest.load_raw(task_id).get("publish")
    words = record.get("thumbnail_text") if isinstance(record, dict) else None
    if not isinstance(words, dict) or not words.get("text"):
        return
    if not os.path.isfile(publish_metadata._base_file(task_id)):
        return
    try:
        publish_metadata.set_text(task_id, words)
    except Exception as exc:
        logger.warning(f"the thumbnail of {task_id} keeps its old words: {exc}")
        notes.append("The thumbnail still has the original words on it; put the "
                     "translated ones on in the YouTube panel.")


# ---------------------------------------------------------------------------
# Work that takes minutes, done behind the editor
# ---------------------------------------------------------------------------

_JOBS: Dict[str, dict] = {}
_DOING = {"translate": "translated", "narrate": "recorded", "make": "made"}
_JOBS_LOCK = threading.Lock()


def job(task_id: str) -> Optional[dict]:
    """What is being translated or made for this video, or was last."""
    with _JOBS_LOCK:
        found = _JOBS.get(task_id)
        return dict(found) if found else None


def _start(task_id: str, kind: str, language: str, work: Callable[[Report], Any]) -> dict:
    with _JOBS_LOCK:
        running = _JOBS.get(task_id)
        if running and running["state"] == "running":
            raise LanguageError(
                "a language version of this video is already being "
                f"{_DOING.get(running['kind'], 'made')}; "
                "wait for it to finish")
        state = _JOBS[task_id] = {
            "kind": kind, "language": language, "name": language_name(language),
            "state": "running", "step": "Starting", "progress": 0.0,
            "error": "", "result": None,
        }

    def report(step: str, share: float) -> None:
        with _JOBS_LOCK:
            state.update(step=step, progress=round(max(0.0, min(1.0, share)), 3))

    def run() -> None:
        try:
            result = work(report)
            with _JOBS_LOCK:
                state.update(state="done", progress=1.0, step="Done", result=result)
        except scene_manifest.SceneError as exc:
            with _JOBS_LOCK:
                state.update(state="failed", error=str(exc))
        except Exception as exc:
            logger.exception(f"language version of {task_id} failed")
            with _JOBS_LOCK:
                state.update(state="failed", error=f"it failed unexpectedly: {exc}")

    threading.Thread(target=run, name=f"language-{task_id[:8]}", daemon=True).start()
    return job(task_id)


def start_translating(task_id: str, language: Any, *, again: bool = False,
                      script: bool = False, texts: bool = True) -> dict:
    """Translate behind the editor; :func:`job` says how far it is."""
    language = _language(language)
    if script and not _script(task_id).strip():
        raise LanguageError("this video has no script to translate")

    def work(report: Report) -> dict:
        found = translate(task_id, language, report, again=again, script=script,
                          texts=texts)
        return {"missing": found["missing"], "lines_missing": found["lines_missing"],
                "script": script}

    return _start(task_id, "translate", language, work)


def start_making(task_id: str, language: Any) -> dict:
    """Make the video behind the editor; :func:`job` says how far it is, and
    at the end which video it made."""
    language = _language(language)
    scene_editor._require_idle(task_id)
    return _start(task_id, "make", language,
                  lambda report: make(task_id, language, report))


def start_narrating(task_id: str, language: Any, voice_name: Any,
                    speed: float = 1.0) -> dict:
    """Record the narration behind the editor; :func:`job` says how far it is.
    ``speed``: 1.0 is the voice's own pace."""
    language = _language(language)
    voice_name = str(voice_name or "").strip()
    _can_narrate(task_id, language, voice_name)

    def work(report: Report) -> dict:
        found = narrate(task_id, language, voice_name, report=report, rate=speed)
        return {"seconds": (found.get("audio") or {}).get("seconds") or 0,
                "voice": voice_name}

    return _start(task_id, "narrate", language, work)
