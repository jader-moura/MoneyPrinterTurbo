"""The same video again in another language.

Pinned here:

* what is written on the video is translated as soon as a language is
  chosen; the script only when it is asked for (for subtitles), sentence by
  sentence and kept by its own words, so a later edit of the script only
  needs its new sentences translated, and a mark for the recording
  (``[pause: 2s]``) stays where it was;
* the narration is a recording made elsewhere, in its own words: each
  original sentence is found in it by the piece of it where it begins;
* subtitles only when asked for, timed by their words in the recording;
* an answer of the model lands on the line whose number it carries, never on
  its neighbour;
* the new video is a video of its own: the pictures are copied, the original
  is left exactly as it was;
* each picture is held for as long as its own words take in the new
  recording, and the title, the card and the sounds sit on the same words;
* what is written on the picture and for YouTube is translated;
* what cannot work is refused before anything is made, and says why.
"""

import dataclasses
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


#: Where each of the three sentences begins among the pieces of ``SAID``:
#: the first is said over the first two.
PLACES = [0, 2, 3]
HEARD_SCRIPT = " ".join(text for text, _, _ in SAID)


def _written_translated(task_id):
    language_version.save(
        task_id, "es", texts=[{"from": old, "to": new} for old, new in WRITTEN.items()]
        + [{"from": "Nine hikers\n\n1959", "to": "Nueve excursionistas\n\n1959"}])


def _made(task_id, storage, heard=None, places=PLACES, *, script=False, **draft):
    """The video made from a recording of its own words: only what is
    written is translated, unless ``script``."""
    if script:
        _translated(task_id)
    else:
        _written_translated(task_id)
    if draft:
        language_version.save(task_id, "es", **draft)
    _uploaded(task_id, storage)

    def seconds(path):
        return NEW_SECONDS if "custom-audio" in str(path) else 30.0

    aligned = (patch.object(llm, "align_sentences", side_effect=places)
               if isinstance(places, Exception)
               else patch.object(llm, "align_sentences", return_value=places))
    with patch.object(recording, "listen", return_value=heard or _heard()), \
            patch.object(language_version.voice_service, "get_audio_duration",
                         side_effect=seconds), aligned:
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
        # Only what is written is needed; the script only for subtitles.
        assert found["missing"] == len(found["texts"])
        assert found["lines_missing"] == len(found["lines"])
        assert found["script"] == "" and found["audio"] is None
        assert found["subtitles"] is False and found["subtitle_text"] == ""

    def test_by_itself_only_what_is_written_is_translated(self, task_root):
        task_id = _video(task_root)
        asked, answer = _answering()
        with patch.object(llm, "_generate_response", side_effect=answer):
            found = language_version.translate(task_id, "es")
        assert found["missing"] == 0 and found["lines_missing"] == len(SPANISH)
        assert not any(old in asked_line for asked_line in sum(asked, [])
                       for old in SPANISH)

    def test_the_model_translates_it_and_it_is_kept(self, task_root):
        task_id = _video(task_root)
        asked, answer = _answering()
        with patch.object(llm, "_generate_response", side_effect=answer):
            found = language_version.translate(task_id, "es", script=True)
        assert found["missing"] == 0
        assert found["script"] == " ".join(f"ES {old}" for old in SPANISH)
        by_words = {row["from"]: row["to"] for row in found["texts"]}
        assert by_words["Igor Dyatlov"] == "ES Igor Dyatlov"
        # A description keeps its lines; a line with no words is not asked.
        assert by_words["Nine hikers\n\n1959"] == "ES Nine hikers\n\n1959"
        assert language_version.draft(task_id, "es")["script"] == found["script"]

    def test_portuguese_is_asked_for_as_brazilian(self, task_root):
        task_id = _video(task_root)
        prompts = []
        _, answer = _answering("PT ")

        def heard(prompt, *args, **kwargs):
            prompts.append(prompt)
            return answer(prompt, *args, **kwargs)

        with patch.object(llm, "_generate_response", side_effect=heard):
            language_version.translate(task_id, "pt", script=True)
        assert prompts and all("Brazilian Portuguese" in prompt for prompt in prompts)
        assert language_version.translated_as("es") == "Spanish"
        assert language_version.draft(task_id, "pt")["name"] == "Portuguese"

    def test_the_script_alone_is_translated_again(self, task_root):
        task_id = _video(task_root)
        _translated(task_id)
        language_version.save(task_id, "es", texts=[
            {"from": "Nine hikers\n\n1959", "to": "Nueve\n\n1959"}])
        asked, answer = _answering("NEW ")
        with patch.object(llm, "_generate_response", side_effect=answer):
            found = language_version.translate(task_id, "es", again=True, script=True,
                                               texts=False)
        assert found["script"] == " ".join(f"NEW {old}" for old in SPANISH)
        by_words = {row["from"]: row["to"] for row in found["texts"]}
        assert by_words["Nine hikers\n\n1959"] == "Nueve\n\n1959"
        assert sorted(sum(asked, [])) == sorted(SPANISH)

    def test_only_what_is_new_is_asked_for_after_the_script_changes(self, task_root):
        task_id = _video(task_root)
        _translated(task_id)
        language_version.save(task_id, "es", texts=[
            {"from": "Nine hikers\n\n1959", "to": "Nueve\n\n1959"}])
        scene_manifest.patch_script(task_id, " ".join(LINES) + " Nobody knows why.")
        asked, answer = _answering()
        with patch.object(llm, "_generate_response", side_effect=answer):
            found = language_version.translate(task_id, "es", script=True)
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
        assert by_words["It is human remains."] == "" and found["lines_missing"] == 1

    def test_a_language_it_does_not_know_is_refused(self, task_root):
        with pytest.raises(language_version.LanguageError, match="not a language"):
            language_version.draft(_video(task_root), "klingon")

    def test_the_subtitle_choice_and_text_are_kept(self, task_root):
        task_id = _video(task_root)
        language_version.save(task_id, "es", subtitles=True, subtitle_text="  Hola. ")
        found = language_version.draft(task_id, "es")
        assert (found["subtitles"], found["subtitle_text"]) == (True, "Hola.")


class TestTheVideosOwnLanguage:
    def test_a_video_made_without_one_has_none_until_it_is_said(self, task_root):
        task_id = _video(task_root)
        assert language_version.describe(task_id)["source"] == {"code": "", "name": ""}
        found = language_version.set_source_language(task_id, "pt")
        assert found["source"] == {"code": "pt", "name": "Portuguese"}
        # Written the way the new-video form writes it, with a region.
        assert scene_manifest.load_raw(task_id)["params"]["video_language"] == "pt-BR"

    def test_one_written_with_a_region_is_read_as_its_language(self, task_root):
        task_id = _video(task_root)
        language_version.set_source_language(task_id, "en")
        assert language_version.source_language(task_id) == "en"


class TestFindingTheSentencesInTheRecording:
    def test_a_recording_is_cut_where_a_sentence_ends_or_the_speaker_stops(self):
        heard = [(0.0, 0.5, "Hola,"), (0.5, 1.0, "amigos."), (1.0, 1.5, "Vamos"),
                 (2.5, 3.0, "ya")]
        assert language_version.pieces_of(heard) == [
            (0.0, 1.0, "Hola, amigos."), (1.0, 1.5, "Vamos"), (2.5, 3.0, "ya")]
        assert [text for _, _, text in language_version.pieces_of(
            heard, at_commas=True)] == ["Hola,", "amigos.", "Vamos", "ya"]

    def test_each_sentence_has_the_pieces_up_to_where_the_next_begins(self):
        pieces = [(0, 1, "a"), (1, 2, "b"), (2, 3, "c"), (3, 4, "d")]
        # The second sentence was joined to the first; the fourth not found.
        found = language_version.heard_sentences([0, 0, 2, None, 3], pieces)
        assert found == [[(0, 1, "a"), (1, 2, "b")], [], [(2, 3, "c")], [],
                         [(3, 4, "d")]]

    def test_the_model_places_each_sentence_and_never_backwards(self):
        answer = json.dumps(["1: 1", "2: 8", "3: 2", "4: 0", "5: 4", "6: 99"])
        with patch.object(llm, "_generate_response", return_value=answer):
            found = llm.align_sentences(
                ["one", "two", "three", "four", "five", "six"],
                [f"p{n}" for n in range(1, 9)], "Spanish")
        # 2 in piece 8 is the one mistake: only it is forgotten, not the
        # sentences after it. 4 is not said; 6 names a piece there is not.
        assert found == [0, None, 1, None, 3, None]

    def test_a_long_script_is_asked_a_few_sentences_at_a_time(self):
        """A local model reads only the end of a long request: 231 sentences
        at once came back with the first 155 unanswered."""
        sentences = [f"sentence {n}" for n in range(1, 41)]
        pieces = [f"piece {n}" for n in range(1, 81)]
        asked = []

        def answer(prompt, *args, **kwargs):
            numbers = [int(n) for n in re.findall(r"^(\d+)\. sentence", prompt, re.MULTILINE)]
            offered = [int(n) for n in re.findall(r"^(\d+)\. piece", prompt, re.MULTILINE)]
            asked.append((numbers, offered))
            # Each sentence is said over two pieces.
            return json.dumps([f"{n}: {2 * n - 1}" for n in numbers])

        with patch.object(llm, "_generate_response", side_effect=answer):
            found = llm.align_sentences(sentences, pieces, "Portuguese")
        assert found == [2 * n for n in range(40)]
        assert len(asked) == 3 and all(len(numbers) <= 15 for numbers, _ in asked)
        # Each request offers a stretch of the pieces, numbered as in the
        # whole recording, from where the sentences before were found.
        (_, first), (_, second), _ = asked
        assert first[0] == 1 and len(first) < len(pieces)
        assert second[0] == 29 and 31 in second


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
        # Its script is what its recording says.
        assert saved["script"] == HEARD_SCRIPT
        assert saved["params"]["video_language"] == "es-ES"
        assert saved["params"]["subtitle_enabled"] is False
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

    def test_the_cuts_keep_the_timelines_clock_when_the_words_drift_from_it(
            self, task_root, storage):
        """The speech model can time the original's words seconds away from
        the subtitle file, which the timeline is cut on (seen: 4.5 seconds
        into a 13-minute video). Moved on the words' clock, a cut lands a
        sentence early or late."""
        task_id = _video(task_root)
        source = str(task_root / task_id)
        real = language_version._words_of

        def drifting(params, subtitle, audio, folder):
            words = real(params, subtitle, audio, folder)
            if folder != source:
                return words
            return [dataclasses.replace(word, start=word.start + 1.5, end=word.end + 1.5)
                    for word in words]

        with patch.object(language_version, "_words_of", side_effect=drifting):
            new_id = _made(task_id, storage)["task_id"]
        durations = [scene["duration"] for scene in scene_manifest.load(new_id)["scenes"]]
        assert durations == [3.5, 4.5, 4.0, 8.0]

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

    def test_with_subtitles_their_text_is_shown_timed_by_the_recording(
            self, task_root, storage):
        new_id = _made(_video(task_root), storage, script=True, subtitles=True)["task_id"]
        saved = scene_manifest.load_raw(new_id)
        assert saved["params"]["subtitle_enabled"] is True
        assert saved["script"] == " ".join(SPANISH.values())
        cues = scene_manifest.narration_segments(new_id)
        assert cues[0]["text"].startswith("La tienda") and cues[0]["start"] == 0.0
        assert [cue["start"] for cue in cues if cue["text"].startswith("Empieza")] == [8.0]

    def test_subtitles_that_are_not_what_the_recording_says_are_refused(
            self, task_root, storage):
        task_id = _video(task_root)
        with pytest.raises(language_version.LanguageError, match="not what the recording"):
            _made(task_id, storage, subtitles=True,
                  subtitle_text="Esto no tiene nada que ver con el guion.")
        assert [path.name for path in task_root.iterdir()] == [task_id]
        assert not any((storage / "language_versions").iterdir())

    def test_when_the_sentences_cannot_be_found_the_pictures_are_spread_evenly(
            self, task_root, storage):
        made = _made(_video(task_root), storage,
                     places=llm.TermGenerationError("no model"))
        durations = [scene["duration"] for scene in
                     scene_manifest.load(made["task_id"])["scenes"]]
        # 30 seconds of the original over 20 of the new one.
        assert durations == pytest.approx([1.6, 2.4, 2.0, 14.0])
        assert any("spread evenly" in note for note in made["notes"])

    def test_it_is_refused_while_a_title_is_not_translated(self, task_root, storage):
        task_id = _video(task_root)
        _written_translated(task_id)
        language_version.save(task_id, "es", texts=[{"from": "Leader", "to": ""}])
        _uploaded(task_id, storage)
        with pytest.raises(language_version.LanguageError, match="1 title"):
            language_version.make(task_id, "es")

    def test_subtitles_with_no_text_are_refused(self, task_root, storage):
        task_id = _video(task_root)
        _written_translated(task_id)
        language_version.save(task_id, "es", subtitles=True)
        _uploaded(task_id, storage)
        with pytest.raises(language_version.LanguageError, match="no text for them"):
            language_version.make(task_id, "es")

    def test_it_is_refused_without_a_recording(self, task_root):
        task_id = _video(task_root)
        _written_translated(task_id)
        with pytest.raises(language_version.LanguageError, match="upload the narration"):
            language_version.make(task_id, "es")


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
        assert (job["state"], job["error"]) == ("done", "")
        assert job["result"] == {"missing": 0, "lines_missing": len(SPANISH), "script": False}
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

    def test_the_language_the_video_is_in_is_saved(self, task_root):
        task_id = _video(task_root)
        client = TestClient(asgi.app)
        saved = client.put(f"/api/v1/tasks/{task_id}/languages", json={"source": "pt"})
        assert saved.status_code == 200, saved.text
        assert saved.json()["data"]["source"] == {"code": "pt", "name": "Portuguese"}
        assert client.put(f"/api/v1/tasks/{task_id}/languages",
                          json={"source": "klingon"}).status_code == 400


class TestRecordedWithAQwenVoice:
    """Step 2 without a recording of one's own: the translated script read by
    a Qwen3-TTS voice, kept as if it had been uploaded."""

    VOICE = "qwen3:Narrator-Male"

    @staticmethod
    def _reading(said):
        def tts(text, voice_name, voice_rate, voice_file, **kwargs):
            said.append({"text": text, "voice": voice_name, "rate": voice_rate})
            with open(voice_file, "wb") as out:
                out.write(b"narration")
            return object()
        return tts

    def _narrated(self, task_id, **kwargs):
        said = []
        with patch.object(language_version.voice_service, "tts",
                          side_effect=self._reading(said)), \
                patch.object(language_version.voice_service, "get_audio_duration",
                             return_value=18.5):
            found = language_version.narrate(task_id, "es", self.VOICE, **kwargs)
        return found, said

    def test_the_translated_script_is_read_and_kept_as_the_narration(self, task_root):
        task_id = _video(task_root)
        _translated(task_id)
        found, said = self._narrated(task_id)
        assert said == [{"text": language_version.translated_script(task_id, "es"),
                         "voice": self.VOICE, "rate": 1.0}]
        assert found["audio"] == {"name": "Recorded with Narrator", "seconds": 18.5,
                                  "voice": self.VOICE}
        folder = task_root / task_id / language_version.FOLDER
        assert (folder / "es.mp3").read_bytes() == b"narration"
        # Nothing of the recording is left beside it.
        assert sorted(p.name for p in folder.iterdir()) == ["es.json", "es.mp3"]

    def test_the_video_narrators_speed_is_not_carried_over(self, task_root):
        # A Kokoro narration at 0.8 made a cloned voice drag in slow motion.
        task_id = _video(task_root)
        _translated(task_id)
        load_raw = language_version.scene_manifest.load_raw
        with patch.object(language_version.scene_manifest, "load_raw",
                          side_effect=lambda tid: {**load_raw(tid),
                                                   "params": {"voice_rate": 0.8}}):
            _, said = self._narrated(task_id)
        assert said[0]["rate"] == 1.0

    def test_a_speed_can_be_chosen(self, task_root):
        task_id = _video(task_root)
        _translated(task_id)
        _, said = self._narrated(task_id, rate=1.1)
        assert said[0]["rate"] == 1.1

    def test_a_text_of_ones_own_is_read_instead(self, task_root):
        task_id = _video(task_root)
        _translated(task_id)
        language_version.save(task_id, "es", narration_text="  Mi propio guion.\nEntero.  ")
        assert language_version.draft(task_id, "es")["narration_text"] == \
            "Mi propio guion.\nEntero."
        _, said = self._narrated(task_id)
        assert said[0]["text"] == "Mi propio guion.\nEntero."
        # The subtitles show what is said.
        kept = language_version._draft(task_id, "es")
        assert language_version._subtitle_text(task_id, "es", kept) == "Mi propio guion.\nEntero."

    def test_pasted_into_an_untranslated_video_nothing_is_translated(self, task_root):
        task_id = _video(task_root)
        language_version.save(task_id, "es", narration_text="Todo mío.")
        with patch.object(llm, "_generate_response",
                          side_effect=AssertionError("not to be asked")):
            _, said = self._narrated(task_id)
        assert said[0]["text"] == "Todo mío."

    def test_the_translated_script_given_back_or_emptied_is_not_ones_own(self, task_root):
        task_id = _video(task_root)
        _translated(task_id)
        script = language_version.translated_script(task_id, "es")
        language_version.save(task_id, "es", narration_text=script)
        assert language_version.draft(task_id, "es")["narration_text"] == ""
        language_version.save(task_id, "es", narration_text="Otro.")
        language_version.save(task_id, "es", narration_text="")
        assert language_version.draft(task_id, "es")["narration_text"] == ""

    def test_translating_the_script_again_replaces_ones_own_text(self, task_root):
        task_id = _video(task_root)
        _translated(task_id)
        language_version.save(task_id, "es", narration_text="Otro.")
        _, answer = _answering("NEW ")
        with patch.object(llm, "_generate_response", side_effect=answer):
            found = language_version.translate(task_id, "es", again=True, script=True,
                                               texts=False)
        assert found["narration_text"] == ""
        assert found["script"].startswith("NEW ")

    def test_a_script_not_translated_yet_is_translated_first(self, task_root):
        task_id = _video(task_root)
        _, answer = _answering()
        with patch.object(llm, "_generate_response", side_effect=answer):
            found, said = self._narrated(task_id)
        assert said[0]["text"].startswith("ES ")
        assert found["lines_missing"] == 0 and found["audio"]["voice"] == self.VOICE

    def test_it_replaces_an_uploaded_recording(self, task_root, storage):
        task_id = _video(task_root)
        _translated(task_id)
        _uploaded(task_id, storage)
        found, _ = self._narrated(task_id)
        assert found["audio"]["name"] == "Recorded with Narrator"

    def test_only_a_qwen_voice_in_a_language_it_speaks(self, task_root):
        task_id = _video(task_root)
        with pytest.raises(language_version.LanguageError, match="Qwen3-TTS voices"):
            language_version.start_narrating(task_id, "es", "en-US-AriaNeural-Female")
        with pytest.raises(language_version.LanguageError, match="does not speak Arabic"):
            language_version.start_narrating(task_id, "ar", self.VOICE)

    def test_not_while_a_video_is_being_made(self, task_root):
        import contextlib
        task_id = _video(task_root)
        _translated(task_id)

        @contextlib.contextmanager
        def taken():
            yield False

        with patch.object(language_version.config, "try_runtime_config_lock", taken), \
                pytest.raises(language_version.LanguageError, match="being made"):
            self._narrated(task_id)
        assert language_version.draft(task_id, "es")["audio"] is None

    def test_a_voice_that_fails_says_so_and_keeps_nothing(self, task_root):
        task_id = _video(task_root)
        _translated(task_id)
        with patch.object(language_version.voice_service, "tts",
                          side_effect=RuntimeError("server gone")), \
                pytest.raises(language_version.LanguageError, match="server gone"):
            language_version.narrate(task_id, "es", self.VOICE)
        assert language_version.draft(task_id, "es")["audio"] is None

    def test_the_route_runs_it_behind_the_editor(self, task_root):
        task_id = _video(task_root)
        _translated(task_id)
        client = TestClient(asgi.app)
        said = []
        with patch.object(language_version.voice_service, "tts",
                          side_effect=self._reading(said)), \
                patch.object(language_version.voice_service, "get_audio_duration",
                             return_value=18.5):
            started = client.post(f"/api/v1/tasks/{task_id}/languages/es/narrate",
                                  json={"voice_name": self.VOICE, "speed": 1.2})
            assert started.status_code == 200, started.text
            for _ in range(400):
                job = language_version.job(task_id)
                if job["state"] != "running":
                    break
                __import__("time").sleep(0.01)
        assert (job["kind"], job["state"], job["error"]) == ("narrate", "done", "")
        assert job["result"] == {"seconds": 18.5, "voice": self.VOICE}
        assert said[0]["rate"] == 1.2


class TestThePage:
    PAGE =__import__("pathlib").Path(__file__).resolve().parents[2] / "resource/public/editor"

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
