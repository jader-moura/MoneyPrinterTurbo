"""A video planned in Video Idea Lab, brought in as one package.

Video Idea Lab is a page on claude.ai where the user decides which ideas
become videos. For each it exports one JSON *package*: the subject, the
script, the scene plan, the YouTube title, description and tags, and the
words for the thumbnail. That page cannot call this app and this app cannot
call it, so the package arrives as text: copied, or as a ``.idea.json`` file.

What this module does
---------------------
* ``parse_idea_package`` - text in, package out, or an error that says what
  is wrong. Pure: no files, no settings.
* ``form_values`` - what the new-video form is filled with.
* ``attach`` / ``load`` - the package is kept with the video as
  ``idea-package.json`` in its folder, so every later step (the task list,
  the YouTube panel, the upload) knows which idea the video is.
* ``write_result`` - ``idea-result.json``, what Video Idea Lab will read to
  mark the idea rendered or published.

Nothing here knows about buttons: the form's Import action calls these, and
a tool that pushes a package in (an MCP server, later) can call the same.

The package is somebody else's text
-----------------------------------
It is parsed as JSON and nothing else. Its scene plan is handed on exactly
as it came - this module wraps it, it does not read it. The only words of
the package that ever reach a file name are the idea's id, checked against
``ID_PATTERN``, and a slug of its title cut down to ``a-z0-9-``.
"""

from __future__ import annotations

import json
import os
import re
from datetime import datetime, timezone
from typing import Any, Iterable, Mapping, Optional

from loguru import logger

from app.utils import utils

KIND = "video-idea-lab.package"
RESULT_KIND = "video-idea-lab.result"

#: The only shape of idea id that may be used in a name.
ID_PATTERN = re.compile(r"^[A-Za-z0-9_-]{6,40}$")

FILE = "idea-package.json"
RESULT_FILE = "idea-result.json"

#: The language of a package is a plain name; the form wants a code.
LANGUAGE_CODES = {
    "english": "en-US",
    "brazilian portuguese": "pt-BR",
    "português do brasil": "pt-BR",
    "portugues do brasil": "pt-BR",
    "portuguese": "pt-BR",
    "português": "pt-BR",
    "spanish": "es-ES",
    "español": "es-ES",
    "french": "fr-FR",
    "german": "de-DE",
    "italian": "it-IT",
}

#: ``idea.format`` -> the form's format.
ASPECTS = {"long": "16:9", "short": "9:16"}


class IdeaPackageError(ValueError):
    """The text is not a package this app can use; the message says why."""


# ---------------------------------------------------------------------------
# reading a package
# ---------------------------------------------------------------------------


def _part(package: Mapping, name: str) -> dict:
    """One part of a package, or nothing when it is missing or misshapen."""
    value = package.get(name)
    return value if isinstance(value, dict) else {}


def _text(value: Any) -> str:
    return value.strip() if isinstance(value, str) else ""


def _strings(value: Any) -> list[str]:
    if not isinstance(value, list):
        return []
    return [item.strip() for item in value if isinstance(item, str) and item.strip()]


def parse_idea_package(text: Any) -> dict:
    """The package a text holds. Raises ``IdeaPackageError`` otherwise.

    Only ``kind``, ``idea.id`` and ``video`` are required. Everything else
    may be missing, and fields this app does not know are kept as they are:
    a later version of Video Idea Lab may say more.
    """
    if isinstance(text, (bytes, bytearray)):
        try:
            text = bytes(text).decode("utf-8-sig")
        except UnicodeDecodeError as exc:
            raise IdeaPackageError("that file is not text") from exc
    if isinstance(text, str):
        if not text.strip():
            raise IdeaPackageError("there is nothing to import")
        try:
            package = json.loads(text.lstrip("﻿"))
        except ValueError as exc:
            raise IdeaPackageError(
                "that is not a package from Video Idea Lab (it is not JSON)"
            ) from exc
    else:
        package = text
    if not isinstance(package, dict) or package.get("kind") != KIND:
        raise IdeaPackageError(
            "that is not a package from Video Idea Lab; use its "
            "\"Copy everything for my video app\" button"
        )
    version = package.get("version")
    if isinstance(version, bool) or not isinstance(version, int) or version < 1:
        raise IdeaPackageError("the package does not say which version it is")
    idea_id = _part(package, "idea").get("id")
    if not isinstance(idea_id, str) or not ID_PATTERN.match(idea_id):
        raise IdeaPackageError("the package has no usable idea id")
    video = package.get("video")
    if not isinstance(video, dict):
        raise IdeaPackageError("the package has no video (subject and script)")
    return package


def summary(package: Mapping) -> dict:
    """What a list shows of the idea a video is."""
    idea = _part(package, "idea")
    channel = _part(package, "channel")
    return {
        "id": _text(idea.get("id")),
        "title": _text(idea.get("title")),
        "channel": _text(channel.get("name")),
        "language": _text(package.get("language")),
    }


def language_code(package: Mapping, offered: Iterable[str]) -> str:
    """The form's code for the package's language, or "" when the name is
    unknown or the form does not offer that language."""
    code = LANGUAGE_CODES.get(_text(package.get("language")).lower(), "")
    return code if code in set(offered) else ""


def match_channel(package: Mapping, channels: Iterable[Mapping]) -> str:
    """The connected YouTube channel the package names, by handle first and
    by name second. "" when none does."""
    wanted = _part(package, "channel")
    handle = _text(wanted.get("youtube")).lstrip("@").lower()
    name = _text(wanted.get("name")).lower()
    rows = list(channels)
    if handle:
        for row in rows:
            if str(row.get("handle") or "").lstrip("@").lower() == handle:
                return str(row.get("id") or "")
    if name:
        for row in rows:
            if str(row.get("title") or "").strip().lower() == name:
                return str(row.get("id") or "")
    return ""


def scene_plan_text(package: Mapping) -> str:
    """The scene plan as the form's box takes it: the JSON text of the very
    object the package carries. "" when the package has none."""
    plan = package.get("scenePlan")
    if plan is None or plan == "":
        return ""
    return json.dumps(plan, ensure_ascii=False, indent=2)


def publish_defaults(package: Mapping) -> dict:
    """What the YouTube panel starts from."""
    youtube = _part(package, "youtube")
    thumbnail = _part(package, "thumbnail")
    title = _text(youtube.get("title"))
    return {
        "title": title,
        "title_options": [
            option for option in _strings(youtube.get("titleOptions")) if option != title
        ],
        "description": _text(youtube.get("description")),
        "tags": _strings(youtube.get("tags")),
        "thumbnail_lines": _strings(thumbnail.get("lines")),
    }


def form_values(
    package: Mapping,
    *,
    languages: Iterable[str] = (),
    channels: Iterable[Mapping] = (),
) -> dict:
    """What the new-video form is filled with, and one line saying what came
    in and what did not."""
    idea = summary(package)
    video = _part(package, "video")
    defaults = publish_defaults(package)
    plan = scene_plan_text(package)
    script = _text(video.get("script"))
    language = language_code(package, languages)
    channel_id = match_channel(package, channels)

    got = [
        name
        for name, present in (
            ("script", script),
            ("scene plan", plan),
            ("YouTube title", defaults["title"]),
            ("description", defaults["description"]),
            ("tags", defaults["tags"]),
            ("thumbnail text", defaults["thumbnail_lines"]),
        )
        if present
    ]
    missing = [
        name
        for name, present in (
            ("script", script),
            ("scene plan", plan),
            ("YouTube title", defaults["title"]),
            ("description", defaults["description"]),
            ("tags", defaults["tags"]),
        )
        if not present
    ]
    notes = []
    if idea["language"] and not language:
        notes.append(
            f"The form has no setting for {idea['language']}, so its language "
            "was left as it was."
        )
    if idea["channel"] and list(channels) and not channel_id:
        notes.append(
            f"No connected YouTube channel is called {idea['channel']}; "
            "choose one yourself."
        )

    who = ", ".join(part for part in (idea["channel"], idea["language"]) if part)
    line = f"Imported: {idea['title'] or idea['id']}" + (f" ({who})" if who else "") + "."
    if got:
        listed = _listed(got)
        line += f" {listed[0].upper()}{listed[1:]}."
    if missing:
        line += f" Missing: {_listed(missing)}."

    return {
        "idea": idea,
        "values": {
            "video_subject": _text(video.get("subject")) or idea["title"],
            "video_script": script,
            "scene_plan": plan,
            "video_language": language,
            "video_aspect": ASPECTS.get(_text(_part(package, "idea").get("format")), ""),
            "youtube_channel_id": channel_id,
        },
        "summary": " ".join([line, *notes]),
        "missing": missing,
        "existing": find(idea["id"], idea["language"]),
    }


def _listed(names: list[str]) -> str:
    if len(names) < 2:
        return "".join(names)
    return ", ".join(names[:-1]) + " and " + names[-1]


# ---------------------------------------------------------------------------
# kept with the video
# ---------------------------------------------------------------------------


def _slug(title: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", title.lower()).strip("-")
    return slug[:30].strip("-") or "video"


def task_name(package: Mapping) -> str:
    """The name of the folder a video made from this package gets:
    ``<slug>__<ideaId>``, with ``-2``, ``-3``... when the idea is made again."""
    idea = summary(package)
    if not ID_PATTERN.match(idea["id"]):
        raise IdeaPackageError("the package has no usable idea id")
    base = f"{_slug(idea['title'])}__{idea['id']}"
    root = utils.task_dir()
    name, count = base, 1
    while os.path.exists(os.path.join(root, name)):
        count += 1
        name = f"{base}-{count}"
    return name


def _file(task_id: str, name: str = FILE) -> str:
    return os.path.join(utils.task_dir(), str(task_id), name)


def attach(task_id: str, package: Mapping) -> None:
    """Keep the whole package with the video."""
    path = _file(task_id)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    temporary = f"{path}.tmp"
    with open(temporary, "w", encoding="utf-8") as handle:
        json.dump(package, handle, ensure_ascii=False, indent=2)
    os.replace(temporary, path)


def load(task_id: str) -> Optional[dict]:
    """The package a video was made from, or ``None`` when it was not made
    from one (or its file can no longer be read)."""
    try:
        with open(_file(task_id), "r", encoding="utf-8") as handle:
            return parse_idea_package(handle.read())
    except FileNotFoundError:
        return None
    except (OSError, IdeaPackageError) as exc:
        logger.warning(f"cannot read the idea package of {task_id}: {exc}")
        return None


def summary_of(task_id: str) -> Optional[dict]:
    package = load(task_id)
    return summary(package) if package else None


def find(idea_id: str, language: str = "") -> list[dict]:
    """The videos already made from an idea in a language, newest first."""
    root = utils.task_dir()
    found = []
    try:
        names = os.listdir(root)
    except OSError:
        return []
    for name in names:
        # Folders made from a package carry the idea id, so the others are
        # not even opened.
        if f"__{idea_id}" not in name:
            continue
        idea = summary_of(name)
        if not idea or idea["id"] != idea_id:
            continue
        if language and idea["language"].lower() != language.lower():
            continue
        try:
            made = os.path.getmtime(_file(name))
        except OSError:
            made = 0.0
        found.append({"task_id": name, "made_at": int(made), **idea})
    return sorted(found, key=lambda row: row["made_at"], reverse=True)


# ---------------------------------------------------------------------------
# the result, for Video Idea Lab to read
# ---------------------------------------------------------------------------


def _iso(moment: float) -> str:
    return datetime.fromtimestamp(moment, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def result(task_id: str) -> dict:
    """What became of the idea: the rendered file, and the upload if there
    was one. Raises ``IdeaPackageError`` when the video is not from a
    package or has not been rendered."""
    package = load(task_id)
    if not package:
        raise IdeaPackageError("this video was not imported from Video Idea Lab")
    from app.services import publish_metadata, timeline, youtube_channel

    try:
        video = youtube_channel.finished_video(task_id)
    except Exception as exc:  # noqa: BLE001 - whatever stops it, there is no file
        raise IdeaPackageError("this video has not been rendered yet") from exc
    try:
        seconds = int(round(timeline.probe_duration(video)))
    except Exception:  # noqa: BLE001 - the length is a nicety
        seconds = None

    sent = publish_metadata.uploads(task_id)
    youtube = None
    if sent:
        last = sent[-1]
        youtube = {
            "videoId": last.get("video_id", ""),
            "url": last.get("url", ""),
            "privacy": last.get("privacy", ""),
            "publishAt": last.get("publish_at") or None,
        }
    idea = summary(package)
    return {
        "kind": RESULT_KIND,
        "version": 1,
        "ideaId": idea["id"],
        "language": idea["language"],
        "videoFile": os.path.abspath(video),
        "durationSeconds": seconds,
        "renderedAt": _iso(os.path.getmtime(video)),
        "youtube": youtube,
    }


def write_result(task_id: str) -> dict:
    """``result``, also left as ``idea-result.json`` in the video's folder."""
    answer = result(task_id)
    path = _file(task_id, RESULT_FILE)
    temporary = f"{path}.tmp"
    with open(temporary, "w", encoding="utf-8") as handle:
        json.dump(answer, handle, ensure_ascii=False, indent=2)
    os.replace(temporary, path)
    return answer


def note_upload(task_id: str) -> None:
    """After an upload: refresh the result file, if the video has an idea."""
    if not os.path.isfile(_file(task_id)):
        return
    try:
        write_result(task_id)
    except Exception as exc:  # noqa: BLE001 - the upload itself went through
        logger.warning(f"could not write the idea result of {task_id}: {exc}")


# ---------------------------------------------------------------------------
# the ideas this app has been given
# ---------------------------------------------------------------------------
#
# Video Idea Lab cannot be asked what ideas it has: its data sits behind the
# user's claude.ai sign-in. What this app can list is every package that has
# reached this computer: the ``.idea.json`` files Video Idea Lab downloaded
# (looked for in the browser's download folder), and every package pasted or
# chosen by hand. Each is kept in ``storage/ideas`` so the list survives the
# download folder being tidied. One idea in one language is one entry; a
# newer export of it replaces the older.

#: A package file larger than this is not one.
MAX_FILE_BYTES = 5 * 1024 * 1024
#: How many files of the download folder are looked at, newest first.
MAX_INBOX_FILES = 300


def _library_dir() -> str:
    return utils.storage_dir("ideas", create=True)


def inbox_dir() -> str:
    """Where Video Idea Lab's downloads land: ``idea_lab_folder`` of the
    settings, or the user's Downloads folder."""
    from app.config import config

    custom = str(config.app.get("idea_lab_folder") or "").strip()
    return custom or os.path.join(os.path.expanduser("~"), "Downloads")


def _key(package: Mapping) -> str:
    """One idea in one language. Safe as a file name: the id is checked, and
    the language is cut down to letters."""
    idea = summary(package)
    return _key_of(idea["id"], idea["language"])


def _key_of(idea_id: Any, language: Any) -> str:
    if not isinstance(idea_id, str) or not ID_PATTERN.match(idea_id):
        raise IdeaPackageError("that is not a usable idea id")
    cut = re.sub(r"[^a-z0-9]+", "-", _text(language).lower()).strip("-")
    return f"{idea_id}.{cut[:30] or 'any'}"


def _exported(package: Mapping) -> str:
    return _text(package.get("exportedAt"))


def _packages_in(text: Any) -> list[dict]:
    """The packages a file holds: one, or several in a list or under
    ``packages`` (an export of everything at once)."""
    try:
        if isinstance(text, (bytes, bytearray)):
            text = bytes(text).decode("utf-8-sig")
        payload = json.loads(str(text).lstrip("﻿"))
    except (ValueError, UnicodeDecodeError):
        return []
    if isinstance(payload, dict) and isinstance(payload.get("packages"), list):
        payload = payload["packages"]
    found = []
    for entry in payload if isinstance(payload, list) else [payload]:
        try:
            found.append(parse_idea_package(entry))
        except IdeaPackageError:
            continue
    return found


def keep(package: Mapping) -> str:
    """Put a package in the list (or replace its older export). Returns its
    key."""
    key = _key(package)
    path = os.path.join(_library_dir(), f"{key}.idea.json")
    try:
        with open(path, "r", encoding="utf-8") as handle:
            if _exported(json.load(handle)) > _exported(package):
                return key  # what is kept is the newer export
    except (OSError, ValueError):
        pass
    temporary = f"{path}.tmp"
    with open(temporary, "w", encoding="utf-8") as handle:
        json.dump(package, handle, ensure_ascii=False, indent=2)
    os.replace(temporary, path)
    return key


def collect() -> int:
    """Bring in the packages waiting in the download folder. Returns how
    many files held one. A folder that is not there is no error: the list is
    then only what was pasted or chosen by hand."""
    folder = inbox_dir()
    try:
        names = [
            name for name in os.listdir(folder)
            if name.lower().endswith((".idea.json", ".ideas.json"))
        ]
    except OSError:
        return 0
    files = []
    for name in names:
        path = os.path.join(folder, name)
        try:
            if os.path.isfile(path) and os.path.getsize(path) <= MAX_FILE_BYTES:
                files.append((os.path.getmtime(path), path))
        except OSError:
            continue
    taken = 0
    # Oldest first, so of two exports without a date the later file wins.
    for _, path in sorted(files, reverse=True)[:MAX_INBOX_FILES][::-1]:
        try:
            with open(path, "rb") as handle:
                packages = _packages_in(handle.read())
        except OSError:
            continue
        for package in packages:
            keep(package)
        taken += bool(packages)
    return taken


def _made_from(idea_id: str, language: str, tasks: list[str]) -> list[str]:
    made = []
    for name in tasks:
        if f"__{idea_id}" not in name:
            continue
        idea = summary_of(name)
        if idea and idea["id"] == idea_id and idea["language"].lower() == language.lower():
            made.append(name)
    return made


def library() -> dict:
    """Every idea this app has been given, newest export first, and the
    channels they are for (to filter by)."""
    collect()
    folder = _library_dir()
    try:
        tasks = os.listdir(utils.task_dir())
    except OSError:
        tasks = []
    rows = []
    for name in os.listdir(folder):
        if not name.endswith(".idea.json"):
            continue
        path = os.path.join(folder, name)
        try:
            with open(path, "r", encoding="utf-8") as handle:
                package = parse_idea_package(handle.read())
            changed = os.path.getmtime(path)
        except (OSError, IdeaPackageError):
            continue
        idea = _part(package, "idea")
        video = _part(package, "video")
        minutes = idea.get("minutes")
        row = summary(package)
        rows.append({
            **row,
            "key": name[: -len(".idea.json")],
            "format": _text(idea.get("format")),
            "status": _text(idea.get("status")),
            "minutes": minutes if isinstance(minutes, (int, float))
            and not isinstance(minutes, bool) else None,
            "exported_at": _exported(package) or _iso(changed),
            "has_script": bool(_text(video.get("script"))),
            "has_plan": bool(scene_plan_text(package)),
            "made": _made_from(row["id"], row["language"], tasks),
        })
    rows.sort(key=lambda row: row["exported_at"], reverse=True)
    return {
        "ideas": rows,
        "channels": sorted({row["channel"] for row in rows if row["channel"]},
                           key=str.lower),
        "folder": inbox_dir(),
    }


def library_text(key: str) -> str:
    """The package of one entry of the list, as its text."""
    if not re.fullmatch(r"[A-Za-z0-9_-]{6,40}\.[a-z0-9-]{1,30}", str(key or "")):
        raise IdeaPackageError("that idea is not in the list")
    try:
        with open(os.path.join(_library_dir(), f"{key}.idea.json"), "r",
                  encoding="utf-8") as handle:
            return handle.read()
    except OSError as exc:
        raise IdeaPackageError("that idea is not in the list any more") from exc


def forget(key: str) -> None:
    """Take an idea off the list. Videos made from it keep their package."""
    library_text(key)  # checks the key
    os.remove(os.path.join(_library_dir(), f"{key}.idea.json"))
    stamps = _stamps()
    if stamps.pop(key, None) is not None:
        _save_stamps(stamps)


# ---------------------------------------------------------------------------
# kept in step by Video Idea Lab itself
# ---------------------------------------------------------------------------
#
# Opened in the Claude desktop app, Video Idea Lab can call this app (through
# the local MCP server, ``tools/idea_lab_mcp.py``). It then keeps the list
# above in step by itself: it says which ideas it has and how fresh each is
# (``sync``), is told which ones this app lacks or holds an older copy of,
# and sends those (``put``). An idea deleted there leaves the list here.
# ``stamps.json`` remembers what was sent this way and how fresh it was, so
# ideas brought in by hand are never removed by a sync.


def _stamps_file() -> str:
    return os.path.join(_library_dir(), "stamps.json")


def _stamps() -> dict:
    try:
        with open(_stamps_file(), "r", encoding="utf-8") as handle:
            data = json.load(handle)
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _save_stamps(stamps: Mapping) -> None:
    temporary = f"{_stamps_file()}.tmp"
    with open(temporary, "w", encoding="utf-8") as handle:
        json.dump(stamps, handle, indent=2)
    os.replace(temporary, _stamps_file())


def put(package: Any, stamp: Any = "") -> str:
    """Take one idea from Video Idea Lab: its package, and how fresh Video
    Idea Lab says it is. What it sends replaces what is kept."""
    package = parse_idea_package(package)
    key = _key(package)
    path = os.path.join(_library_dir(), f"{key}.idea.json")
    temporary = f"{path}.tmp"
    with open(temporary, "w", encoding="utf-8") as handle:
        json.dump(package, handle, ensure_ascii=False, indent=2)
    os.replace(temporary, path)
    stamps = _stamps()
    stamps[key] = str(stamp or "")
    _save_stamps(stamps)
    return key


def sync(ideas: Any, complete: bool = False) -> dict:
    """Video Idea Lab says what it has: ``[{id, language, stamp}]``. Returns
    the ones to send (not kept here, or kept with another stamp). With
    ``complete`` (the list is everything it has), ideas it sent before and
    no longer has are taken off the list."""
    stamps = _stamps()
    folder = _library_dir()
    seen, wanted = set(), []
    for entry in ideas if isinstance(ideas, list) else []:
        if not isinstance(entry, dict):
            continue
        try:
            key = _key_of(entry.get("id"), entry.get("language"))
        except IdeaPackageError:
            continue
        seen.add(key)
        kept = os.path.isfile(os.path.join(folder, f"{key}.idea.json"))
        if not kept or stamps.get(key) != str(entry.get("stamp") or ""):
            wanted.append({"id": entry["id"], "language": _text(entry.get("language"))})
    removed = 0
    if complete:
        for key in [key for key in stamps if key not in seen]:
            try:
                os.remove(os.path.join(folder, f"{key}.idea.json"))
            except OSError:
                pass
            del stamps[key]
            removed += 1
        if removed:
            _save_stamps(stamps)
    return {"wanted": wanted, "removed": removed, "kept": len(seen) - len(wanted)}


def results() -> list[dict]:
    """What became of every idea on the list that a video was made from."""
    answer = []
    for row in library()["ideas"]:
        videos = []
        for task_id in row["made"]:
            try:
                videos.append({"taskId": task_id, "rendered": True, **result(task_id)})
            except IdeaPackageError:
                videos.append({"taskId": task_id, "rendered": False})
        if videos:
            answer.append({"ideaId": row["id"], "language": row["language"],
                           "videos": videos})
    return answer
