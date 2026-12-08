"""The same video again in another language.

Pinned here:

* the script is translated sentence by sentence and kept by its own words,
  so a later edit of the script only needs its new sentences translated, and
  a mark for the recording (``[pause: 2s]``) stays where it was;
* an answer of the model lands on the line whose number it carries, never on
  its neighbour;
* the new video is a video of its own: the pictures are copied, the original
  is left exactly as it was;
* each picture is held for as long as its own words take in the new
  recording, and the title, the card and the sounds sit on the same words;
* what is written on the picture and for YouTube is translated;
* what cannot work is refused before anything is made, and says why.
"""

import json
import re
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

from app import asgi
from app.services import direction_preview, language_version, llm
from app.services import recording, scene_manifest, task_artifacts
from app.services import state as sm
from app.utils import utils

from test.services.test_direction_preview import (  # noqa: F401 - fixtures
    LINES,
    _from_the_subtitles,
    _task,
    forgotten,
    task_root,
)

SPANISH = {
    "The tent was still standing, led by Igor Dyatlov.":
        "La tienda seguía en pie, dirigida por Igor Dyatlov.",
    "He starts to dig.": "Empieza a cavar.",
    "It is human remains.": "Son restos humanos.",
}
WRITTEN = {
    "pass": "paso", "Dyatlov": "Diátlov", "Nine hikers": "Nueve excursionistas",
    "Igor Dyatlov": "Ígor Diátlov", "Leader": "Jefe",
}
# When each part of the Spanish narration is said in its recording.
SAID = [
    ("La tienda seguía en pie", 0.0, 3.0),
    ("dirigida por Igor Dyatlov", 3.5, 6.0),
    ("Empieza a cavar", 8.0, 10.0),
    ("Son restos humanos", 12.0, 15.0),
]
NEW_SECONDS = 20.0


@pytest.fixture(autouse=True)
def timed_from_the_subtitles():
    with _from_the_subtitles():
        yield


@pytest.fixture(autouse=True)
def storage(tmp_path, monkeypatch):
    """Uploads and half-made videos go under the test's own folder."""
    root = tmp_path / "storage"

    def storage_dir(sub_dir: str = "", create: bool = False):
        target = root / sub_dir if sub_dir else root
        if create:
            target.mkdir(parents=True, exist_ok=True)
        return str(target)

    monkeypatch.setattr(utils, "storage_dir", storage_dir)
    language_version._JOBS.clear()
    return root


def _heard():
    words = []
    for text, start, end in SAID:
        spoken = text.split()
        step = (end - start) / len(spoken)
        words += [(start + at * step, start + (at + 1) * step, word)
                  for at, word in enumerate(spoken)]
    return words


def _video(task_root):
    """A directed video of four pictures: 0-2.4, 2.4-6, 6-9 and 9-30."""
    task_id = _task(task_root)
    scenes = scene_manifest.load(task_id)["scenes"]
    first = scenes[0]
    scenes = [
        {**first, "id": f"scene{number}", "duration": length}
        for number, length in enumerate((2.4, 3.6, 3.0, 21.0))
    ]
    scene_manifest.save_scenes(task_id, scenes)
    task_artifacts.patch_script_data(task_id, publish={
        "title": "pass", "description": "Nine hikers\n\n1959", "tags": ["Dyatlov"]})
    return task_id


def _translated(task_id):
    language_version.save(
        task_id, "es",
        [{"from": old, "to": new} for old, new in SPANISH.items()],
        [{"from": old, "to": new} for old, new in WRITTEN.items()]
        + [{"from": "Nine hikers\n\n1959", "to": "Nueve excursionistas\n\n1959"}])


def _uploaded(task_id, storage):
    staged = storage / "new_video_audio"
    staged.mkdir(parents=True, exist_ok=True)
    (staged / "abc.mp3").write_bytes(b"spanish narration")
    return language_version.keep_audio(task_id, "es", "abc.mp3", "narracion.mp3")


def _made(task_id, storage, heard=None):
    _translated(task_id)
    _uploaded(task_id, storage)

    def seconds(path):
        return NEW_SECONDS if "custom-audio" in str(path) else 30.0

    with patch.object(recording, "listen", return_value=heard or _heard()), \
            patch.object(language_version.voice_service, "get_audio_duration",
                         side_effect=seconds):
        return language_version.make(task_id, "es")


def _answering(prefix="ES "):
    """A model that translates by putting ``prefix`` before each line."""
    asked = []

    def answer(prompt, *args, **kwargs):
        lines = re.findall(r"^(\d+)\. (.*)$", prompt.split("### Lines")[1], re.MULTILINE)
        asked.append([text for _, text in lines])
        return json.dumps([
            f"{number}: {prefix}{re.sub(r'   [(]at most .*$', '', text)}"
            for number, text in lines])

    return asked, answer


class TestTheScriptAsSentences:
    def test_a_line_is_divided_where_a_sentence_ends(self):
        assert language_version.sentences_of("One, two. Three? Four\nFive!") == [
            ["One, two.", "Three?", "Four"], ["Five!"]]

    def test_a_recording_mark_stays_with_the_sentence_before_it(self):
        assert language_version.sentences_of("Who was he? [pause: 3.5s] Nobody.") == [
            ["Who was he? [pause: 3.5s]", "Nobody."]]


class TestTheTimeMap:
    def test_it_goes_evenly_between_the_moments_it_knows(self):
        mapped = language_version.time_map([(2.0, 3.0), (4.0, 9.0)], 10.0, 12.0)
        assert [mapped(at) for at in (0, 1, 2, 3, 4, 10)] == [0, 1.5, 3, 6, 9, 12]

    def test_it_never_goes_backwards_and_goes_on_past_the_end(self):
        mapped = language_version.time_map([(2.0, 5.0), (3.0, 4.0)], 10.0, 8.0)
        moments = [mapped(at / 2) for at in range(0, 25)]
        assert moments == sorted(moments)
        assert mapped(11.0) == mapped(10.0) + 1.0


class TestTranslatingLines:
    def test_an_answer_lands_on_the_line_whose_number_it_carries(self):
        def answer(prompt, *args, **kwargs):
            return json.dumps(["2: dos", "1: uno", "3: tres [pause: 1s]"])

        with patch.object(llm, "_generate_response", side_effect=answer):
            found = llm.translate_lines(["one", "two", "three [pause: 1s]"], "Spanish")
        assert found == ["uno", "dos", "tres [pause: 1s]"]

    def test_a_mark_the_model_dropped_is_put_back(self):
        with patch.object(llm, "_generate_response", return_value='["1: Quién era?"]'):
            found = llm.translate_lines(["Who was he? [pause: 3.5s]"], "Spanish")
        assert found == ["Quién era? [pause: 3.5s]"]

    def test_a_line_left_out_is_asked_for_alone_and_stays_empty_if_still_not_given(self):
        calls = []

        def answer(prompt, *args, **kwargs):
            calls.append(prompt)
            return '["1: uno"]'

        with patch.object(llm, "_generate_response", side_effect=answer), \
                patch.object(llm, "_max_retries", 1):
            found = llm.translate_lines(["one", "two"], "Spanish")
        assert found == ["uno", ""]
        assert len(calls) == 2 and "2. two" in calls[1] and "1. one" not in calls[1]


class TestTheDraft:
    def test_everything_said_and_written_is_listed_untranslated_at_first(self, task_root):
        found = language_version.draft(_video(task_root), "es")
        assert [row["from"] for row in found["lines"]] == list(SPANISH)
        assert {row["from"] for row in found["texts"]} == {
            *WRITTEN, "Nine hikers\n\n1959"}
        assert found["missing"] == len(found["lines"]) + len(found["texts"])
        assert found["script"] == "" and found["audio"] is None

    def test_the_model_translates_it_and_it_is_kept(self, task_root):
        task_id = _video(task_root)
        asked, answer = _answering()
        with patch.object(llm, "_generate_response", side_effect=answer):
            found = language_version.translate(task_id, "es")
        assert found["missing"] == 0
        assert found["script"] == " ".join(f"ES {old}" for old in SPANISH)
        by_words = {row["from"]: row["to"] for row in found["texts"]}
        assert by_words["Igor Dyatlov"] == "ES Igor Dyatlov"
        # A description keeps its lines; a line with no words is not asked.
        assert by_words["Nine hikers\n\n1959"] == "ES Nine hikers\n\n1959"
        assert language_version.draft(task_id, "es")["script"] == found["script"]

    def test_only_what_is_new_is_asked_for_after_the_script_changes(self, task_root):
        task_id = _video(task_root)
        _translated(task_id)
        language_version.save(task_id, "es", texts=[
            {"from": "Nine hikers\n\n1959", "to": "Nueve\n\n1959"}])
        scene_manifest.patch_script(task_id, " ".join(LINES) + " Nobody knows why.")
        asked, answer = _answering()
        with patch.object(llm, "_generate_response", side_effect=answer):
            found = language_version.translate(task_id, "es")
        assert asked == [["Nobody knows why."]]
        assert found["lines"][0]["to"] == SPANISH[found["lines"][0]["from"]]
        assert found["lines"][-1]["to"] == "ES Nobody knows why."

    def test_a_correction_by_hand_is_kept_and_an_empty_one_forgotten(self, task_root):
        task_id = _video(task_root)
        _translated(task_id)
        found = language_version.save(task_id, "es", [
            {"from": "He starts to dig.", "to": "  Se pone   a cavar. "},
            {"from": "It is human remains.", "to": ""}])
        by_words = {row["from"]: row["to"] for row in found["lines"]}
        assert by_words["He starts to dig."] == "Se pone a cavar."
        assert by_words["It is human remains."] == "" and found["missing"] == 1

    def test_a_language_it_does_not_know_is_refused(self, task_root):
        with pytest.raises(language_version.LanguageError, match="not a language"):
            language_version.draft(_video(task_root), "klingon")


class TestMakingTheVideo:
    def test_it_is_a_video_of_its_own_and_the_original_is_untouched(
            self, task_root, storage):
        task_id = _video(task_root)
        before = (task_root / task_id / "script.json").read_text(encoding="utf-8")
        made = _made(task_id, storage)
        new_id = made["task_id"]
        assert new_id != task_id and (task_root / new_id / "1.png").is_file()
        assert (task_root / task_id / "script.json").read_text(encoding="utf-8") == before
        saved = scene_manifest.load_raw(new_id)
        assert saved["language_version"]["of"] == task_id
        assert saved["language_version"]["language"] == "es"
        assert saved["script"] == " ".join(SPANISH.values())
        assert saved["audio_duration"] == NEW_SECONDS and not saved["audio_stale"]
        # Nothing in it points back into the original's folder.
        assert task_id not in json.dumps({**saved, "language_version": None})
        assert (task_root / new_id / "custom-audio.mp3").read_bytes() == b"spanish narration"
        assert not (task_root / new_id / "audio.mp3").exists()
        assert language_version.describe(task_id)["versions"] == [
            {"language": "es", "name": "Spanish", "task_id": new_id, "audio": True}]
        assert language_version.describe(new_id)["of"] == {
            "task_id": task_id, "language": "es", "name": "Spanish"}

    def test_each_picture_is_held_for_its_own_words_in_the_new_recording(
            self, task_root, storage):
        new_id = _made(_video(task_root), storage)["task_id"]
        manifest = scene_manifest.load(new_id)
        # The cuts were at 2.4, 6 and 9 seconds: where "led by", "He starts"
        # and "It is" begin. Those begin at 3.5, 8 and 12 in Spanish.
        assert [scene["duration"] for scene in manifest["scenes"]] == [3.5, 4.5, 4.0, 8.0]
        assert [cue["text"] for cue in scene_manifest.narration_segments(new_id)] == [
            text for text, _, _ in SAID]
        assert [scene["narration"] for scene in manifest["scenes"]] == [
            text for text, _, _ in SAID]

    def test_the_title_the_card_and_the_sounds_are_on_the_same_words(
            self, task_root, storage):
        task_id = _video(task_root)
        old = direction_preview.describe(task_id)
        new = direction_preview.describe(_made(task_id, storage)["task_id"])
        assert new["state"] == "ready"
        assert (new["title"]["text"], new["title"]["tagline"]) == (
            "Diátlov", "Nueve excursionistas")
        assert new["title"]["start"] == old["title"]["start"] == 0.0
        (card,), (was,) = new["cards"], old["cards"]
        assert (card["title"], card["subtitle"]) == ("Ígor Diátlov", "Jefe")
        assert (was["start"], card["start"]) == (2.4, 3.5)
        # The music was out from "He starts to dig" (6s); that is said at 8s.
        assert old["music_off"][0][0] == 6.0 and new["music_off"][0][0] == 8.0

    def test_what_is_written_for_youtube_is_translated(self, task_root, storage):
        new_id = _made(_video(task_root), storage)["task_id"]
        saved = scene_manifest.load_raw(new_id)
        assert saved["params"]["video_subject"] == "paso"
        assert saved["publish"]["title"] == "paso"
        assert saved["publish"]["tags"] == ["Diátlov"]

    def test_it_is_refused_while_a_sentence_is_not_translated(self, task_root, storage):
        task_id = _video(task_root)
        _translated(task_id)
        language_version.save(task_id, "es", [{"from": "He starts to dig.", "to": ""}])
        _uploaded(task_id, storage)
        with pytest.raises(language_version.LanguageError, match="1 sentence"):
            language_version.make(task_id, "es")

    def test_it_is_refused_without_a_recording(self, task_root):
        task_id = _video(task_root)
        _translated(task_id)
        with pytest.raises(language_version.LanguageError, match="upload the narration"):
            language_version.make(task_id, "es")

    def test_a_recording_of_another_text_is_refused_and_nothing_is_left(
            self, task_root, storage):
        task_id = _video(task_root)
        other = [(float(at), at + 0.5, word) for at, word in enumerate(
            "esto no tiene nada que ver con el guion".split())]
        with pytest.raises(language_version.LanguageError, match="another text"):
            _made(task_id, storage, heard=other)
        assert [path.name for path in task_root.iterdir()] == [task_id]
        assert not any((storage / "language_versions").iterdir())


class TestTheRoutes:
    def test_translating_runs_behind_the_editor_and_says_when_it_is_done(self, task_root):
        task_id = _video(task_root)
        sm.state.delete_task(task_id)
        client = TestClient(asgi.app)
        _, answer = _answering()
        with patch.object(llm, "_generate_response", side_effect=answer):
            started = client.post(
                f"/api/v1/tasks/{task_id}/languages/es/translate", json={})
            assert started.status_code == 200, started.text
            for _ in range(200):
                job = client.get(
                    f"/api/v1/tasks/{task_id}/languages").json()["data"]["job"]
                if job["state"] != "running":
                    break
        assert (job["state"], job["error"], job["result"]) == ("done", "", {"missing": 0})
        found = client.get(f"/api/v1/tasks/{task_id}/languages/es").json()["data"]
        assert found["name"] == "Spanish" and found["missing"] == 0

    def test_a_correction_is_saved_and_a_wrong_language_is_a_400(self, task_root):
        task_id = _video(task_root)
        client = TestClient(asgi.app)
        saved = client.put(f"/api/v1/tasks/{task_id}/languages/es", json={
            "lines": [{"from": "He starts to dig.", "to": "Empieza a cavar."}]})
        assert saved.status_code == 200, saved.text
        assert "Empieza a cavar." in [
            row["to"] for row in saved.json()["data"]["lines"]]
        assert client.get(
            f"/api/v1/tasks/{task_id}/languages/klingon").status_code == 400


class TestThePage:
    PAGE = __import__("pathlib").Path(__file__).resolve().parents[2] / "resource/public/editor"

    def test_the_panel_docks_with_the_others_and_its_script_is_loaded_first(self):
        html = (self.PAGE / "index.html").read_text(encoding="utf-8")
        script = (self.PAGE / "editor.js").read_text(encoding="utf-8")
        assert 'id="languages-toggle"' in html and 'id="languages-panel"' in html
        # editor.js names closeLanguages when it builds the dock.
        assert html.index("editor-languages.js") < html.index('src="editor.js"')
        assert "[ui.languagesToggle, ui.languagesPanel, closeLanguages]" in script

    def test_every_element_the_script_asks_for_is_on_the_page(self):
        html = (self.PAGE / "index.html").read_text(encoding="utf-8")
        script = (self.PAGE / "editor-languages.js").read_text(encoding="utf-8")
        wanted = set(re.findall(r'langEl\("([a-z-]+)"\)', script))
        assert wanted and all(f'id="{name}"' in html for name in wanted), [
            name for name in wanted if f'id="{name}"' not in html]
