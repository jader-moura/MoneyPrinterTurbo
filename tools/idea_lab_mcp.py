"""A local MCP server through which Video Idea Lab reaches this app.

Video Idea Lab is a page on claude.ai. Opened in the Claude desktop app, it
may call MCP servers that run on this computer; this is the one it calls.
It is a thin door: every tool is one request to the app's own API on this
computer, and the app does the work (``app/services/idea_package.py``).

It speaks MCP over stdin/stdout (one JSON-RPC message per line) and needs
nothing but Python: no packages, so the Claude app can start it with any
Python. Nothing is printed to stdout but protocol messages.

Settings, from the environment:
    VIDEO_APP_URL      where the app answers (default http://127.0.0.1:8080)
    VIDEO_APP_API_KEY  the app's api_key, when it has one
"""

from __future__ import annotations

import json
import os
import sys
import urllib.error
import urllib.request

APP = os.environ.get("VIDEO_APP_URL", "http://127.0.0.1:8080").rstrip("/")
KEY = os.environ.get("VIDEO_APP_API_KEY", "")
NAME = "video-app"
VERSION = "1.0.0"
PROTOCOL = "2025-06-18"


class AppError(Exception):
    pass


def app(method: str, path: str, body=None):
    """One request to the app. Returns the ``data`` of its answer."""
    headers = {"Accept": "application/json"}
    data = None
    if body is not None:
        data = json.dumps(body).encode("utf-8")
        headers["Content-Type"] = "application/json"
    if KEY:
        headers["x-api-key"] = KEY
    request = urllib.request.Request(
        f"{APP}/api/v1{path}", data=data, method=method, headers=headers
    )
    try:
        with urllib.request.urlopen(request, timeout=60) as reply:
            answer = json.loads(reply.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        try:
            message = json.loads(exc.read().decode("utf-8")).get("message", "")
        except Exception:  # noqa: BLE001 - whatever the body is, it is no message
            message = ""
        raise AppError(message or f"the video app answered {exc.code}") from exc
    except (urllib.error.URLError, OSError, ValueError) as exc:
        raise AppError(
            f"the video app is not answering at {APP}; start it and try again"
        ) from exc
    return answer.get("data") if isinstance(answer, dict) else answer


def app_status(arguments):
    listed = app("GET", "/ideas")
    return {
        "running": True,
        "url": APP,
        "editor": f"{APP}/editor/",
        "ideas": len(listed.get("ideas", [])),
    }


def sync_ideas(arguments):
    return app("POST", "/ideas/sync", {
        "ideas": arguments.get("ideas") or [],
        "complete": bool(arguments.get("complete")),
    })


def put_idea(arguments):
    return app("PUT", "/ideas", {
        "package": arguments.get("package"),
        "stamp": str(arguments.get("stamp") or ""),
    })


def idea_results(arguments):
    return app("GET", "/ideas/results")


TOOLS = {
    "app_status": (app_status, "Whether the video app is running on this computer, "
                   "and how many ideas it holds.",
                   {"type": "object", "properties": {}}),
    "sync_ideas": (sync_ideas, "Tell the video app which ideas Video Idea Lab has. "
                   "Answers with `wanted`: the ideas to send with put_idea (not held "
                   "there, or held with another stamp). With `complete` true, the "
                   "list is everything, and ideas sent before that are no longer in "
                   "it are removed from the app's list.",
                   {"type": "object", "required": ["ideas"], "properties": {
                       "ideas": {"type": "array", "items": {
                           "type": "object", "required": ["id"], "properties": {
                               "id": {"type": "string"},
                               "language": {"type": "string"},
                               "stamp": {"type": ["string", "number"],
                                         "description": "Changes when the idea does, "
                                                        "e.g. its updatedAt."}}}},
                       "complete": {"type": "boolean"}}}),
    "put_idea": (put_idea, "Send one idea to the video app as its package (kind "
                 "video-idea-lab.package), with the stamp given to sync_ideas. It "
                 "replaces the copy the app holds and appears in the app's Ideas "
                 "window. Nothing is rendered or published.",
                 {"type": "object", "required": ["package"], "properties": {
                     "package": {"type": "object"},
                     "stamp": {"type": ["string", "number"]}}}),
    "idea_results": (idea_results, "What became of the ideas videos were made from: "
                     "for each, its videos, whether each is rendered (file, length, "
                     "when) and its YouTube upload if there was one.",
                     {"type": "object", "properties": {}}),
}


def answer(request_id, result=None, error=None):
    message = {"jsonrpc": "2.0", "id": request_id}
    if error is not None:
        message["error"] = error
    else:
        message["result"] = result
    sys.stdout.write(json.dumps(message, ensure_ascii=False) + "\n")
    sys.stdout.flush()


def handle(message):
    method = message.get("method")
    request_id = message.get("id")
    params = message.get("params") or {}
    if request_id is None:
        return  # a notification: nothing to answer
    if method == "initialize":
        answer(request_id, {
            "protocolVersion": params.get("protocolVersion") or PROTOCOL,
            "capabilities": {"tools": {}},
            "serverInfo": {"name": NAME, "version": VERSION},
        })
    elif method == "ping":
        answer(request_id, {})
    elif method == "tools/list":
        answer(request_id, {"tools": [
            {"name": name, "description": about, "inputSchema": schema}
            for name, (_, about, schema) in TOOLS.items()
        ]})
    elif method == "tools/call":
        tool = TOOLS.get(params.get("name"))
        if not tool:
            answer(request_id, error={"code": -32602, "message": "no such tool"})
            return
        try:
            result = tool[0](params.get("arguments") or {})
        except AppError as exc:
            answer(request_id, {"content": [{"type": "text", "text": str(exc)}],
                                "isError": True})
            return
        answer(request_id, {
            "content": [{"type": "text", "text": json.dumps(result, ensure_ascii=False)}],
            "structuredContent": result if isinstance(result, dict) else {"result": result},
        })
    else:
        answer(request_id, error={"code": -32601, "message": f"unknown method {method}"})


def main():
    sys.stdin.reconfigure(encoding="utf-8")
    sys.stdout.reconfigure(encoding="utf-8")
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            message = json.loads(line)
        except ValueError:
            continue
        if isinstance(message, dict):
            handle(message)


if __name__ == "__main__":
    main()
