"""FLUX 3 Klein as one more picture model: offered when its server is set up,
sent a caption the language model wrote, and given the card by the others."""

import base64

import pytest
import requests

from app.services import flux3_image as flux
from app.services import llm, material

URL = "http://flux.test/v1"
PNG = b"\x89PNG-not-really"


class Answer:
    def __init__(self, body, status=200):
        self._body, self.status_code = body, status

    def json(self):
        if isinstance(self._body, Exception):
            raise self._body
        return self._body

    def raise_for_status(self):
        if self.status_code >= 400:
            raise requests.HTTPError(str(self.status_code))


@pytest.fixture
def server(monkeypatch):
    """A FLUX 3 server and an image server, both faked; returns the calls."""
    calls = []
    state = {"other": "zimage-turbo", "flux": None, "llm": "A full caption.", "llm_calls": 0}
    monkeypatch.setattr(flux, "base_url", lambda: URL)
    monkeypatch.setitem(material.config.app, "openai_image_base_url", "http://other.test/v1")
    flux._PROMPTS.clear()
    flux._CAPTIONS.clear()

    def get(url, **_):
        calls.append(("GET", url))
        if url == "http://flux.test/prompts":
            return Answer({"t2i": "Expand the request."})
        if url == "http://flux.test/health":
            return Answer({"ok": True, "resident": state["flux"]})
        if url == "http://other.test/health":
            return Answer({"ok": True, "resident": state["other"]})
        raise AssertionError(url)

    def post(url, json=None, **_):
        calls.append(("POST", url, json))
        if url.endswith("/unload"):
            return Answer({"resident": None})
        if url == "http://flux.test/v1/images/generations":
            return Answer({"data": [{"b64_json": base64.b64encode(PNG).decode()}]})
        raise AssertionError(url)

    def write(prompt, **_):
        state["llm_calls"] += 1
        state["asked"] = prompt
        if isinstance(state["llm"], Exception):
            raise state["llm"]
        return state["llm"]

    monkeypatch.setattr(flux.requests, "get", get)
    monkeypatch.setattr(flux.requests, "post", post)
    monkeypatch.setattr(llm, "_generate_response", write)
    monkeypatch.setattr(llm, "unload_ollama_model", lambda *a, **k: True)
    return calls, state


def drawn(calls):
    return [c[2] for c in calls if c[0] == "POST" and c[1].endswith("/generations")]


def test_it_is_offered_only_when_its_server_is_set_up(monkeypatch):
    assert flux.models() == []
    monkeypatch.setattr(flux, "base_url", lambda: URL)
    assert flux.models() == ["flux3-klein"]
    monkeypatch.setattr(material, "_local_image_models", lambda timeout: ["zimage-turbo"])
    monkeypatch.setattr(material, "google_image_models", lambda: ["google:x"])
    assert material.image_models() == ["zimage-turbo", "flux3-klein", "google:x"]
    assert material.image_model_options(["flux3-klein"])[0]["label"] == "FLUX 3 Klein"


def test_a_picture_is_drawn_from_the_caption_the_language_model_wrote(server):
    calls, state = server
    data, detail = flux.request({"model": "flux3-klein", "prompt": "a red fox",
                                 "size": "1536x1024"})
    assert (data, detail) == (PNG, "")
    assert drawn(calls) == [{"model": "flux3-klein", "prompt": "A full caption.",
                             "size": "1536x1024"}]
    assert "Expand the request." in state["asked"]
    assert "TARGET CANVAS: 3:2\na red fox" in state["asked"]
    assert flux.last_caption() == "A full caption."


def test_the_other_image_server_drops_its_model_first(server):
    calls, _ = server
    flux.request({"model": "flux3-klein", "prompt": "a red fox", "size": "1024x1024"})
    posts = [c[1] for c in calls if c[0] == "POST"]
    assert posts == ["http://other.test/unload", "http://flux.test/v1/images/generations"]


def test_an_idle_image_server_is_not_asked_to_unload(server):
    calls, state = server
    state["other"] = None
    flux.request({"model": "flux3-klein", "prompt": "a red fox", "size": "1024x1024"})
    assert "http://other.test/unload" not in [c[1] for c in calls]


def test_the_same_prompt_keeps_its_caption(server):
    _, state = server
    for _ in range(2):
        flux.request({"model": "flux3-klein", "prompt": "a red fox", "size": "1024x1024"})
    assert state["llm_calls"] == 1


@pytest.mark.parametrize("answer", ["", "Error: no model", RuntimeError("down")])
def test_without_a_caption_the_prompt_is_sent_as_typed(server, answer):
    calls, state = server
    state["llm"] = answer
    data, _ = flux.request({"model": "flux3-klein", "prompt": "a red fox",
                            "size": "1024x1024"})
    assert data == PNG
    assert drawn(calls)[0]["prompt"] == "a red fox"
    assert flux.last_caption() == ""
    assert flux._CAPTIONS == {}


def test_a_change_to_a_picture_goes_as_the_instruction(server):
    calls, state = server
    flux.request({"model": "flux3-klein", "prompt": "make it night",
                  "size": "1024x1024", "image": "QUJD", "follow": "picture"})
    assert drawn(calls) == [{"model": "flux3-klein", "prompt": "make it night",
                             "size": "1024x1024", "image": "QUJD"}]
    assert state["llm_calls"] == 0


def test_reference_pictures_are_refused_not_ignored(server):
    calls, _ = server
    data, detail = flux.request({"model": "flux3-klein", "prompt": "x",
                                 "references": ["QUJD"]})
    assert data is None and "reference" in detail
    assert drawn(calls) == []


def test_a_stopped_server_says_what_to_start(server, monkeypatch):
    def refuse(url, **_):
        if url.endswith("/generations"):
            raise requests.exceptions.ConnectionError("refused")
        return Answer({})

    monkeypatch.setattr(flux.requests, "post", refuse)
    data, detail = flux.request({"model": "flux3-klein", "prompt": "a red fox"})
    assert data is None
    assert "not answering" in detail and "local_services/flux3/server.py" in detail


def test_the_servers_reason_is_passed_on(server, monkeypatch):
    monkeypatch.setattr(flux.requests, "post", lambda url, **_: Answer(
        {"error": "RuntimeError: out of memory"}, 500))
    data, detail = flux.request({"model": "flux3-klein", "prompt": "a red fox"})
    assert data is None and "out of memory" in detail


def test_not_set_up_says_so():
    data, detail = flux.request({"model": "flux3-klein", "prompt": "a red fox"})
    assert data is None and "flux3_image_base_url" in detail


def test_the_image_request_is_routed_to_it(server):
    data, detail = material._request_openai_image(
        "http://other.test/v1/images/generations",
        {"model": "flux3-klein", "prompt": "a red fox", "size": "1024x1024"})
    assert (data, detail) == (PNG, "")


def test_flux3_drops_its_model_before_another_model_draws(server):
    calls, state = server
    state["flux"] = "flux3-klein"
    flux.release()
    assert ("POST", "http://flux.test/unload", {}) in calls
    calls.clear()
    state["flux"] = None
    flux.release()
    assert [c for c in calls if c[0] == "POST"] == []


def test_release_survives_a_stopped_server(monkeypatch):
    monkeypatch.setattr(flux, "base_url", lambda: URL)

    def refuse(*_, **__):
        raise requests.exceptions.ConnectionError("refused")

    monkeypatch.setattr(flux.requests, "get", refuse)
    flux.release()
