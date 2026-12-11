"""The user's own YouTube channels: sign in, send a finished video, and see
and correct what is already on a channel.

Why this is a separate module
-----------------------------
``publish_metadata`` prepares what goes up (title, description, tags,
thumbnail) and never talks to YouTube. ``upload_post`` hands the file to a
paid service that posts it. This module talks to YouTube itself, as the user,
through a Google Cloud project of their own: no service in between, and the
only one of the three that can read a channel back.

Several channels
----------------
Each sign-in adds one channel (Google asks which one when an account has
more than one). Channels are kept by their id in
``storage/youtube/channels.json`` with their own refresh token, so channels
of different Google accounts sit side by side and every call names the one
it is for. That file and ``client_secret.json`` beside it are secrets;
``storage/`` is not in git.

What Google does not allow yet
------------------------------
A video sent through a Cloud project YouTube has not audited is locked as
private, and its owner cannot make it public afterwards. Reading a channel
and correcting a video that is already there are not limited that way.
``describe`` says so (``upload_locked_note``) for the panel to show next to
the button, rather than letting the user find out on the channel.
"""

from __future__ import annotations

import base64
import hashlib
import html
import io
import json
import os
import re
import secrets
import threading
import time
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, HTTPServer
from typing import Any, Optional
from urllib.parse import parse_qs, urlencode, urlparse

import requests
from loguru import logger

from app.config import config
from app.services import idea_package, publish_metadata, scene_manifest
from app.utils import utils

SceneError = scene_manifest.SceneError


class YouTubeError(SceneError):
    """Something YouTube or Google refused, in words the panel can show."""


#: Read and change the channel's videos, and upload to it. One scope: it
#: covers ``videos.insert`` too, and a second line on Google's consent page
#: would only be one more thing to tick.
SCOPE = "https://www.googleapis.com/auth/youtube"

API = "https://www.googleapis.com/youtube/v3"
UPLOAD_API = "https://www.googleapis.com/upload/youtube/v3"

PRIVACY = ("private", "unlisted", "public")

#: YouTube's own limits.
MAX_TITLE = 100
MAX_DESCRIPTION = 5000

#: How long a sign-in waits for the user to come back from Google.
SIGNIN_SECONDS = 300

#: One piece of an upload. A multiple of 256 KiB, as the protocol requires.
CHUNK = 8 * 1024 * 1024

#: YouTube refuses a thumbnail over 2 MB.
MAX_THUMBNAIL_BYTES = 2 * 1024 * 1024

UPLOAD_LOCKED_NOTE = (
    "Until YouTube has audited your Google Cloud project, a video sent from "
    "here is locked as private and cannot be made public afterwards. Send "
    "one only to try it out, or after the audit."
)

_TIMEOUT = 30

_lock = threading.RLock()
#: The sign-in in progress, or the last one. One at a time.
_signin: dict = {"status": "idle"}
#: task_id -> the upload of that video in progress, or its last one.
_uploads: dict[str, dict] = {}


# ---------------------------------------------------------------------------
# files
# ---------------------------------------------------------------------------


def _dir() -> str:
    return utils.storage_dir("youtube", create=True)


def client_file() -> str:
    custom = str(config.app.get("youtube_client_secret_file") or "").strip()
    return custom or os.path.join(_dir(), "client_secret.json")


def _channels_file() -> str:
    return os.path.join(_dir(), "channels.json")


def _client() -> dict:
    """The OAuth client of the user's Google Cloud project."""
    path = client_file()
    if not os.path.isfile(path):
        raise YouTubeError(
            "YouTube is not set up on this computer: there is no "
            f"client_secret.json in {os.path.dirname(path)}"
        )
    try:
        with open(path, "r", encoding="utf-8") as handle:
            payload = json.load(handle)
    except (OSError, ValueError) as exc:
        raise YouTubeError(f"client_secret.json cannot be read: {exc}") from exc
    client = payload.get("installed") or payload.get("web") or {}
    if not client.get("client_id") or not client.get("client_secret"):
        raise YouTubeError(
            "client_secret.json is not the file of a Desktop OAuth client"
        )
    client.setdefault("auth_uri", "https://accounts.google.com/o/oauth2/auth")
    client.setdefault("token_uri", "https://oauth2.googleapis.com/token")
    return client


def _load() -> dict:
    try:
        with open(_channels_file(), "r", encoding="utf-8") as handle:
            payload = json.load(handle)
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as exc:
        raise YouTubeError(f"the saved channels cannot be read: {exc}") from exc
    channels = payload.get("channels") if isinstance(payload, dict) else None
    return dict(channels) if isinstance(channels, dict) else {}


def _store(channels: dict) -> None:
    path = _channels_file()
    temporary = f"{path}.{secrets.token_hex(4)}.tmp"
    with open(temporary, "w", encoding="utf-8") as handle:
        json.dump({"channels": channels}, handle, ensure_ascii=False, indent=2)
    os.replace(temporary, path)


def _public(channel: dict) -> dict:
    """A channel without its tokens."""
    return {
        "id": channel.get("id", ""),
        "title": channel.get("title", ""),
        "handle": channel.get("handle", ""),
        "picture": channel.get("picture", ""),
        "added_at": channel.get("added_at"),
    }


def channels() -> list[dict]:
    with _lock:
        saved = _load()
    return sorted(
        (_public(channel) for channel in saved.values()),
        key=lambda channel: str(channel["title"]).lower(),
    )


def _channel(channel_id: str) -> dict:
    with _lock:
        channel = _load().get(str(channel_id or ""))
    if not channel:
        raise YouTubeError("that channel is not connected on this computer")
    return channel


def remove_channel(channel_id: str) -> list[dict]:
    """Forget a channel here, and tell Google the sign-in is over."""
    with _lock:
        saved = _load()
        channel = saved.pop(str(channel_id or ""), None)
        if channel is None:
            raise YouTubeError("that channel is not connected on this computer")
        _store(saved)
    token = channel.get("refresh_token")
    if token:
        try:
            requests.post(
                "https://oauth2.googleapis.com/revoke",
                data={"token": token},
                timeout=_TIMEOUT,
            )
        except requests.RequestException as exc:
            # Forgotten here either way; the token dies on its own unused.
            logger.warning(f"could not revoke the YouTube sign-in: {exc}")
    return channels()


# ---------------------------------------------------------------------------
# talking to Google
# ---------------------------------------------------------------------------


def _reason(response: requests.Response) -> str:
    """What Google said went wrong, without its HTML."""
    try:
        payload = response.json()
    except ValueError:
        return f"HTTP {response.status_code}"
    error = payload.get("error") if isinstance(payload, dict) else None
    if isinstance(error, dict):
        text = str(error.get("message") or "")
    else:
        text = str(payload.get("error_description") or error or "")
    text = html.unescape(re.sub(r"<[^>]+>", "", text)).strip()
    return text or f"HTTP {response.status_code}"


def _token_request(data: dict) -> dict:
    client = _client()
    try:
        response = requests.post(
            client["token_uri"],
            data={
                "client_id": client["client_id"],
                "client_secret": client["client_secret"],
                **data,
            },
            timeout=_TIMEOUT,
        )
    except requests.RequestException as exc:
        raise YouTubeError(f"Google could not be reached: {exc}") from exc
    if response.status_code != 200:
        raise YouTubeError(f"Google refused the sign-in: {_reason(response)}")
    return response.json()


def _access_token(channel_id: str) -> str:
    """A token that works now, renewed when the saved one has run out."""
    with _lock:
        saved = _load()
        channel = saved.get(str(channel_id or ""))
        if not channel:
            raise YouTubeError("that channel is not connected on this computer")
        if (
            channel.get("access_token")
            and float(channel.get("expires_at") or 0) > time.time() + 60
        ):
            return channel["access_token"]
        try:
            granted = _token_request(
                {
                    "grant_type": "refresh_token",
                    "refresh_token": channel.get("refresh_token", ""),
                }
            )
        except YouTubeError as exc:
            raise YouTubeError(
                f"the sign-in of \"{channel.get('title', '')}\" has run out "
                f"({exc}). Connect the channel again."
            ) from exc
        channel["access_token"] = granted["access_token"]
        channel["expires_at"] = time.time() + float(granted.get("expires_in", 3600))
        if granted.get("refresh_token"):
            channel["refresh_token"] = granted["refresh_token"]
        saved[channel["id"]] = channel
        _store(saved)
        return channel["access_token"]


def _call(
    token: str,
    method: str,
    path: str,
    params: Optional[dict] = None,
    body: Optional[dict] = None,
) -> dict:
    try:
        response = requests.request(
            method,
            f"{API}/{path}",
            params=params,
            json=body,
            headers={"Authorization": f"Bearer {token}"},
            timeout=_TIMEOUT,
        )
    except requests.RequestException as exc:
        raise YouTubeError(f"YouTube could not be reached: {exc}") from exc
    if response.status_code >= 400:
        raise YouTubeError(f"YouTube refused: {_reason(response)}")
    return response.json() if response.content else {}


def _api(channel_id: str, method: str, path: str, **kwargs: Any) -> dict:
    return _call(_access_token(channel_id), method, path, **kwargs)


# ---------------------------------------------------------------------------
# signing in
# ---------------------------------------------------------------------------


def signin_status() -> dict:
    with _lock:
        return {
            key: value for key, value in _signin.items() if not key.startswith("_")
        }


def cancel_signin() -> dict:
    """Stop waiting for a sign-in the user walked away from (Google refused
    the account, the tab was closed): nothing comes back to say so."""
    with _lock:
        server = _signin.pop("_server", None)
        if server is not None:
            server.finished = True
        if _signin.get("status") == "waiting":
            _signin.clear()
            _signin.update(status="idle", message="")
    return signin_status()


def _own_channel(token: str) -> dict:
    """The channel a fresh token is for."""
    payload = _call(
        token,
        "GET",
        "channels",
        params={"part": "snippet,contentDetails", "mine": "true"},
    )
    items = payload.get("items") or []
    if not items:
        raise YouTubeError("that Google account has no YouTube channel")
    item = items[0]
    snippet = item.get("snippet") or {}
    return {
        "id": item["id"],
        "title": str(snippet.get("title") or ""),
        "handle": str(snippet.get("customUrl") or ""),
        "picture": str(
            ((snippet.get("thumbnails") or {}).get("default") or {}).get("url") or ""
        ),
        "uploads": str(
            ((item.get("contentDetails") or {}).get("relatedPlaylists") or {}).get(
                "uploads"
            )
            or ""
        ),
    }


def _finish_signin(code: str, redirect: str, verifier: str) -> dict:
    granted = _token_request(
        {
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": redirect,
            "code_verifier": verifier,
        }
    )
    if not granted.get("refresh_token"):
        raise YouTubeError("Google gave no lasting sign-in; try once more")
    channel = _own_channel(granted["access_token"])
    channel.update(
        refresh_token=granted["refresh_token"],
        access_token=granted["access_token"],
        expires_at=time.time() + float(granted.get("expires_in", 3600)),
        added_at=int(time.time()),
    )
    with _lock:
        saved = _load()
        saved[channel["id"]] = channel
        _store(saved)
    return _public(channel)


_PAGE = (
    "<!doctype html><meta charset='utf-8'><title>YouTube</title>"
    "<body style='font:16px system-ui;margin:15vh auto;max-width:32em;"
    "text-align:center'><h2>{title}</h2><p>{text}</p></body>"
)


def begin_signin() -> dict:
    """Open a door for Google to come back through, and say where to send
    the user. The door is a one-use page on this computer, on a port of its
    own, closed as soon as it is used or after ``SIGNIN_SECONDS``."""
    client = _client()
    state = secrets.token_urlsafe(24)
    verifier = secrets.token_urlsafe(64)
    challenge = (
        base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest())
        .rstrip(b"=")
        .decode()
    )

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args: Any) -> None:  # keep the query out of logs
            return

        def _page(self, status: int, title: str, text: str) -> None:
            body = _PAGE.format(
                title=html.escape(title), text=html.escape(text)
            ).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self) -> None:  # noqa: N802 - the name http.server calls
            query = parse_qs(urlparse(self.path).query)
            if (query.get("state") or [""])[0] != state:
                # A favicon request, or a page that is not ours.
                self._page(404, "Nothing here", "")
                return
            refused = (query.get("error") or [""])[0]
            code = (query.get("code") or [""])[0]
            try:
                if refused or not code:
                    raise YouTubeError(
                        "the sign-in was cancelled"
                        if refused == "access_denied"
                        else f"Google refused the sign-in: {refused or 'no code'}"
                    )
                channel = _finish_signin(code, redirect, verifier)
            except SceneError as exc:
                with _lock:
                    _signin.update(status="failed", message=str(exc))
                self._page(400, "The channel was not connected", str(exc))
            else:
                with _lock:
                    _signin.update(status="done", channel=channel, message="")
                self._page(
                    200,
                    f"{channel['title']} is connected",
                    "You can close this tab and go back to the editor.",
                )
            self.server.finished = True  # type: ignore[attr-defined]

    with _lock:
        previous = _signin.get("_server")
        if previous is not None:
            previous.finished = True
        server = HTTPServer(("127.0.0.1", 0), Handler)
        server.finished = False  # type: ignore[attr-defined]
        server.timeout = 1
        redirect = f"http://127.0.0.1:{server.server_address[1]}"
        _signin.clear()
        _signin.update(status="waiting", message="", _server=server)

    def serve() -> None:
        deadline = time.time() + SIGNIN_SECONDS
        try:
            while not server.finished and time.time() < deadline:  # type: ignore[attr-defined]
                server.handle_request()
        finally:
            server.server_close()
            with _lock:
                if _signin.get("_server") is server:
                    _signin.pop("_server", None)
                    if _signin.get("status") == "waiting":
                        _signin.update(
                            status="failed",
                            message="nobody came back from Google in time",
                        )

    threading.Thread(target=serve, name="youtube-signin", daemon=True).start()

    url = client["auth_uri"] + "?" + urlencode(
        {
            "client_id": client["client_id"],
            "redirect_uri": redirect,
            "response_type": "code",
            "scope": SCOPE,
            "access_type": "offline",
            # ``consent`` so Google hands out a refresh token every time, and
            # ``select_account`` because the point is a second account.
            "prompt": "consent select_account",
            "state": state,
            "code_challenge": challenge,
            "code_challenge_method": "S256",
        }
    )
    return {"url": url, "seconds": SIGNIN_SECONDS}


# ---------------------------------------------------------------------------
# what is on a channel
# ---------------------------------------------------------------------------


def _row(item: dict) -> dict:
    snippet = item.get("snippet") or {}
    status = item.get("status") or {}
    thumbnails = snippet.get("thumbnails") or {}
    picture = (thumbnails.get("medium") or thumbnails.get("default") or {}).get("url")
    return {
        "id": item.get("id", ""),
        "url": f"https://www.youtube.com/watch?v={item.get('id', '')}",
        "title": str(snippet.get("title") or ""),
        "description": str(snippet.get("description") or ""),
        "tags": [str(tag) for tag in snippet.get("tags") or []],
        "picture": str(picture or ""),
        "published_at": str(snippet.get("publishedAt") or ""),
        "privacy": str(status.get("privacyStatus") or ""),
        "publish_at": str(status.get("publishAt") or ""),
        "upload_status": str(status.get("uploadStatus") or ""),
        "views": int((item.get("statistics") or {}).get("viewCount") or 0),
    }


def videos(channel_id: str, page: str = "") -> dict:
    """The channel's uploads, newest first, 25 at a time."""
    channel = _channel(channel_id)
    uploads = channel.get("uploads") or ""
    if not uploads:
        raise YouTubeError("that channel has no uploads list; connect it again")
    params = {"part": "contentDetails", "playlistId": uploads, "maxResults": 25}
    if page:
        params["pageToken"] = page
    listed = _api(channel_id, "GET", "playlistItems", params=params)
    ids = [
        (item.get("contentDetails") or {}).get("videoId")
        for item in listed.get("items") or []
    ]
    ids = [video for video in ids if video]
    rows: list[dict] = []
    if ids:
        details = _api(
            channel_id,
            "GET",
            "videos",
            params={"part": "snippet,status,statistics", "id": ",".join(ids)},
        )
        by_id = {item.get("id"): item for item in details.get("items") or []}
        rows = [_row(by_id[video]) for video in ids if video in by_id]
    return {
        "channel": _public(channel),
        "videos": rows,
        "next": str(listed.get("nextPageToken") or ""),
    }


def _when(value: Optional[str]) -> str:
    """A publishing time as YouTube wants it (UTC), or "" for none. A time
    without a zone is the computer's own clock: that is what the panel's
    date box gives."""
    text = str(value or "").strip()
    if not text:
        return ""
    try:
        moment = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError as exc:
        raise YouTubeError(f"that is not a date and time: {text}") from exc
    if moment.tzinfo is None:
        moment = moment.astimezone()
    if moment.timestamp() <= time.time():
        raise YouTubeError("the time to publish at has already passed")
    return moment.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")


def _visibility(privacy: Optional[str], publish_at: Optional[str]) -> dict:
    """The ``status`` fields for a visibility. A video with a time to publish
    at is private until then: YouTube takes the time on no other."""
    at = _when(publish_at)
    if at:
        return {"privacyStatus": "private", "publishAt": at}
    value = str(privacy or "private").strip().lower()
    if value not in PRIVACY:
        raise YouTubeError(f"visibility must be one of: {', '.join(PRIVACY)}")
    return {"privacyStatus": value}


def _text(title: Optional[str], description: Optional[str]) -> tuple[str, str]:
    title = str(title or "").strip()
    description = str(description or "").strip()
    if not title:
        raise YouTubeError("the video needs a title")
    if len(title) > MAX_TITLE:
        raise YouTubeError(f"the title is {len(title)} characters; YouTube takes {MAX_TITLE}")
    if len(description) > MAX_DESCRIPTION:
        raise YouTubeError(
            f"the description is {len(description)} characters; "
            f"YouTube takes {MAX_DESCRIPTION}"
        )
    if "<" in title + description or ">" in title + description:
        raise YouTubeError("YouTube does not take < or > in a title or description")
    return title, description


def _tags(tags: Any) -> list[str]:
    if isinstance(tags, str):
        tags = tags.split(",")
    return [str(tag).strip() for tag in tags or [] if str(tag).strip()]


def update_video(
    channel_id: str,
    video_id: str,
    *,
    title: Optional[str] = None,
    description: Optional[str] = None,
    tags: Any = None,
    privacy: Optional[str] = None,
    publish_at: Optional[str] = None,
) -> dict:
    """Correct a video that is on the channel. Only what is given changes."""
    found = _api(
        channel_id,
        "GET",
        "videos",
        params={"part": "snippet,status", "id": video_id},
    ).get("items") or []
    if not found:
        raise YouTubeError("that video is not on this channel")
    current = found[0]
    snippet = dict(current.get("snippet") or {})
    status = dict(current.get("status") or {})

    new_title, new_description = _text(
        snippet.get("title") if title is None else title,
        snippet.get("description") if description is None else description,
    )
    # ``videos.update`` replaces the whole part: what is left out is erased,
    # so the category and language the video has are sent back as they are.
    body_snippet = {
        "title": new_title,
        "description": new_description,
        "tags": snippet.get("tags") or [] if tags is None else _tags(tags),
        "categoryId": snippet.get("categoryId") or _category(),
    }
    for kept in ("defaultLanguage", "defaultAudioLanguage"):
        if snippet.get(kept):
            body_snippet[kept] = snippet[kept]

    body_status = {
        key: status[key]
        for key in (
            "privacyStatus", "embeddable", "license", "publicStatsViewable",
            "selfDeclaredMadeForKids", "containsSyntheticMedia",
        )
        if key in status
    }
    if privacy is not None or publish_at:
        body_status.update(_visibility(privacy, publish_at))
    elif status.get("publishAt"):
        body_status["publishAt"] = status["publishAt"]

    updated = _api(
        channel_id,
        "PUT",
        "videos",
        params={"part": "snippet,status"},
        body={"id": video_id, "snippet": body_snippet, "status": body_status},
    )
    row = _row(updated)
    row["views"] = None  # this answer carries no statistics
    return row


# ---------------------------------------------------------------------------
# sending a finished video
# ---------------------------------------------------------------------------


def _category() -> str:
    return str(config.app.get("youtube_category_id") or "22")


def finished_video(task_id: str) -> str:
    """The video file to send: the newest ``final-*.mp4`` of the task."""
    directory = utils.task_dir(task_id)
    finals = [
        os.path.join(directory, name)
        for name in os.listdir(directory)
        if name.startswith("final-") and name.endswith(".mp4")
    ]
    if not finals:
        raise YouTubeError("this video has not been made yet; render it first")
    return max(finals, key=os.path.getmtime)


def upload_status(task_id: str) -> dict:
    with _lock:
        return dict(_uploads.get(task_id) or {"status": "idle"})


def describe(task_id: str = "") -> dict:
    """Everything the panel shows before a button is pressed."""
    ready = os.path.isfile(client_file())
    answer = {
        "ready": ready,
        "setup_note": ""
        if ready
        else (
            "YouTube is not set up on this computer: put the client_secret.json "
            f"of a Desktop OAuth client in {os.path.dirname(client_file())}"
        ),
        "channels": channels() if ready else [],
        "signin": signin_status(),
        "privacy": list(PRIVACY),
        "upload_locked_note": UPLOAD_LOCKED_NOTE
        if not config.app.get("youtube_project_audited")
        else "",
    }
    if task_id:
        # A channel disconnected since it was chosen is no choice any more.
        chosen = publish_metadata.channel(task_id)
        known = {channel["id"] for channel in answer["channels"]}
        answer["channel_id"] = chosen if chosen in known else ""
        answer["upload"] = upload_status(task_id)
        answer["uploads"] = publish_metadata.uploads(task_id)
        try:
            answer["file"] = os.path.basename(finished_video(task_id))
        except (SceneError, OSError):
            answer["file"] = ""
    return answer


def choose_channel(task_id: str, channel_id: str) -> dict:
    """Say which channel a video is for ("" for none). Kept with the video."""
    channel_id = str(channel_id or "").strip()
    if channel_id:
        _channel(channel_id)
    publish_metadata.set_channel(task_id, channel_id)
    return describe(task_id)


def _progress(task_id: str, **changes: Any) -> None:
    with _lock:
        _uploads.setdefault(task_id, {}).update(changes)


def _send_file(channel_id: str, path: str, body: dict, task_id: str) -> dict:
    """YouTube's resumable upload: open a session, then send the file in
    pieces, asking where it got to whenever a piece does not arrive."""
    total = os.path.getsize(path)
    try:
        opened = requests.post(
            f"{UPLOAD_API}/videos",
            params={"uploadType": "resumable", "part": "snippet,status"},
            json=body,
            headers={
                "Authorization": f"Bearer {_access_token(channel_id)}",
                "X-Upload-Content-Type": "video/mp4",
                "X-Upload-Content-Length": str(total),
            },
            timeout=_TIMEOUT,
        )
    except requests.RequestException as exc:
        raise YouTubeError(f"YouTube could not be reached: {exc}") from exc
    if opened.status_code >= 400 or not opened.headers.get("Location"):
        raise YouTubeError(f"YouTube refused the video: {_reason(opened)}")
    session = opened.headers["Location"]

    sent = 0
    failures = 0
    with open(path, "rb") as handle:
        while True:
            handle.seek(sent)
            piece = handle.read(CHUNK)
            try:
                response = requests.put(
                    session,
                    data=piece,
                    headers={
                        "Authorization": f"Bearer {_access_token(channel_id)}",
                        "Content-Length": str(len(piece)),
                        # Nothing left to send: ask what became of it.
                        "Content-Range": f"bytes {sent}-{sent + len(piece) - 1}/{total}"
                        if piece
                        else f"bytes */{total}",
                    },
                    timeout=600,
                )
            except requests.RequestException as exc:
                response = None
                problem = str(exc)
            else:
                problem = _reason(response) if response.status_code >= 400 else ""

            if response is not None and response.status_code in (200, 201):
                _progress(task_id, sent=total)
                return response.json()
            if response is not None and response.status_code == 308:
                # "bytes=0-N": YouTube has everything up to N.
                reached = response.headers.get("Range", "")
                sent = int(reached.rsplit("-", 1)[1]) + 1 if "-" in reached else 0
                failures = 0
                _progress(task_id, sent=sent)
                continue
            if response is not None and response.status_code < 500:
                raise YouTubeError(f"YouTube refused the video: {problem}")

            failures += 1
            if failures > 5:
                raise YouTubeError(f"the upload kept failing: {problem}")
            time.sleep(min(2 ** failures, 30))
            try:
                asked = requests.put(
                    session,
                    headers={
                        "Authorization": f"Bearer {_access_token(channel_id)}",
                        "Content-Length": "0",
                        "Content-Range": f"bytes */{total}",
                    },
                    timeout=_TIMEOUT,
                )
            except requests.RequestException:
                continue
            if asked.status_code in (200, 201):
                _progress(task_id, sent=total)
                return asked.json()
            if asked.status_code == 308:
                reached = asked.headers.get("Range", "")
                sent = int(reached.rsplit("-", 1)[1]) + 1 if "-" in reached else 0
                _progress(task_id, sent=sent)


def _thumbnail_bytes(path: str) -> tuple[bytes, str]:
    """The thumbnail as YouTube takes it: the file itself when it is small
    enough, a JPEG of it when it is not."""
    if os.path.getsize(path) <= MAX_THUMBNAIL_BYTES:
        with open(path, "rb") as handle:
            return handle.read(), "image/png"
    from PIL import Image

    with Image.open(path) as picture:
        picture = picture.convert("RGB")
        while True:
            for quality in (92, 85, 75, 60):
                buffer = io.BytesIO()
                picture.save(buffer, "JPEG", quality=quality)
                if buffer.tell() <= MAX_THUMBNAIL_BYTES:
                    return buffer.getvalue(), "image/jpeg"
            # Still too heavy at the lowest quality worth sending: smaller.
            picture = picture.resize(
                (max(1, picture.width * 4 // 5), max(1, picture.height * 4 // 5))
            )


def set_thumbnail(channel_id: str, video_id: str, path: str) -> None:
    data, kind = _thumbnail_bytes(path)
    try:
        response = requests.post(
            f"{UPLOAD_API}/thumbnails/set",
            params={"videoId": video_id, "uploadType": "media"},
            data=data,
            headers={
                "Authorization": f"Bearer {_access_token(channel_id)}",
                "Content-Type": kind,
            },
            timeout=120,
        )
    except requests.RequestException as exc:
        raise YouTubeError(f"YouTube could not be reached: {exc}") from exc
    if response.status_code >= 400:
        raise YouTubeError(_reason(response))


def _upload(task_id: str, channel: dict, path: str, body: dict) -> None:
    try:
        video = _send_file(channel["id"], path, body, task_id)
        video_id = video["id"]
        warning = ""
        try:
            picture = publish_metadata.thumbnail_file(task_id)
        except SceneError:
            picture = ""
        if picture:
            try:
                set_thumbnail(channel["id"], video_id, picture)
            except SceneError as exc:
                # The video is up; a thumbnail can be put on by hand.
                warning = f"The video is up, but its thumbnail was refused: {exc}"
        status = video.get("status") or {}
        entry = {
            "channel_id": channel["id"],
            "channel": channel.get("title", ""),
            "video_id": video_id,
            "url": f"https://www.youtube.com/watch?v={video_id}",
            "studio_url": f"https://studio.youtube.com/video/{video_id}/edit",
            "privacy": str(status.get("privacyStatus") or ""),
            "publish_at": str(status.get("publishAt") or ""),
            "at": int(time.time()),
            "warning": warning,
        }
        publish_metadata.add_upload(task_id, entry)
        idea_package.note_upload(task_id)
        _progress(task_id, status="done", message=warning, **entry)
    except Exception as exc:  # noqa: BLE001 - the thread must say why it ended
        if not isinstance(exc, SceneError):
            logger.exception(f"YouTube upload of {task_id} failed")
        _progress(task_id, status="failed", message=str(exc))


def start_upload(
    task_id: str,
    channel_id: str = "",
    *,
    privacy: Optional[str] = "private",
    publish_at: Optional[str] = None,
    made_for_kids: bool = False,
    synthetic: bool = False,
) -> dict:
    """Send the finished video with the title, description, tags and
    thumbnail kept for it. Returns at once; ``upload_status`` follows it."""
    channel_id = str(channel_id or "").strip() or publish_metadata.channel(task_id)
    if not channel_id:
        raise YouTubeError("choose the channel to send this video to")
    channel = _channel(channel_id)
    record = publish_metadata.describe(task_id)
    title, description = _text(record.get("title"), record.get("description"))
    path = finished_video(task_id)
    body = {
        "snippet": {
            "title": title,
            "description": description,
            "tags": _tags(record.get("tags")),
            "categoryId": _category(),
        },
        "status": {
            **_visibility(privacy, publish_at),
            "selfDeclaredMadeForKids": bool(made_for_kids),
            "containsSyntheticMedia": bool(synthetic),
        },
    }
    _access_token(channel_id)  # a sign-in that has run out is said now

    with _lock:
        if (_uploads.get(task_id) or {}).get("status") == "uploading":
            raise YouTubeError("this video is already being sent")
        _uploads[task_id] = {
            "status": "uploading",
            "sent": 0,
            "total": os.path.getsize(path),
            "channel": channel.get("title", ""),
            "message": "",
        }
    threading.Thread(
        target=_upload,
        args=(task_id, channel, path, body),
        name=f"youtube-upload-{task_id}",
        daemon=True,
    ).start()
    return upload_status(task_id)
