"""Qwen3-TTS voices: listed from their folders, chosen like any voice, and
the server run only around a narration."""

import json
from unittest.mock import patch

import pytest

from app.services import new_video, voice
from app.services import qwen3_tts


def make_voice(folder, name, gender="Female", **more):
    path = folder / name
    path.mkdir(parents=True)
    (path / "reference.wav").write_bytes(b"RIFF")
    (path / "voice.json").write_text(json.dumps(
        {"name": name, "gender": gender, "transcript": "Hello there.", **more}),
        encoding="utf-8")
    return path


@pytest.fixture
def voices(tmp_path, monkeypatch):
    folder = tmp_path / "voices"
    folder.mkdir()
    monkeypatch.setattr(qwen3_tts, "voices_dir", lambda: folder)
    return folder


def test_voices_are_read_from_their_folders(voices):
    make_voice(voices, "Zed", "Male")
    make_voice(voices, "Ana", "Female")
    make_voice(voices, "Plain", "")
    (voices / "half-made").mkdir()  # no voice.json: not a voice
    assert qwen3_tts.voice_names() == [
        "qwen3:Ana-Female", "qwen3:Plain", "qwen3:Zed-Male"]
    assert voice.get_qwen3_voices() == qwen3_tts.voice_names()


def test_an_unreadable_voice_is_skipped(voices):
    make_voice(voices, "Ana")
    broken = voices / "Broken"
    broken.mkdir()
    (broken / "voice.json").write_text("{not json", encoding="utf-8")
    assert qwen3_tts.voice_names() == ["qwen3:Ana-Female"]


@pytest.mark.parametrize("name, expected", [
    ("qwen3:Ana-Female", "Ana"),
    ("qwen3:Deep Narrator-Male", "Deep Narrator"),
    ("qwen3:Plain", "Plain"),
])
def test_the_server_gets_the_voice_without_prefix_or_gender(name, expected):
    assert qwen3_tts.server_voice(name) == expected


def test_qwen3_voices_belong_to_their_own_service(voices):
    make_voice(voices, "Ana")
    assert voice.is_qwen3_voice("qwen3:Ana-Female")
    assert not voice.is_azure_v1_voice("qwen3:Ana-Female")
    assert new_video.server_of("qwen3:Ana-Female") == "qwen3"
    listed = new_video.voices("qwen3")
    ids = [v["id"] for group in listed["groups"] for v in group["voices"]]
    assert ids == ["qwen3:Ana-Female"]
    assert listed["notes"] == []


def test_no_voices_yet_says_where_to_make_one(voices):
    notes = new_video.voices("qwen3")["notes"]
    assert len(notes) == 1 and "Voices" in notes[0]


def test_delete_removes_the_folder_case_blind(voices):
    path = make_voice(voices, "Ana")
    assert qwen3_tts.delete_voice("qwen3:ana-Female") == "Ana"
    assert not path.exists()
    with pytest.raises(qwen3_tts.Qwen3Error):
        qwen3_tts.delete_voice("Ana")


def test_reference_file_of_a_voice(voices):
    path = make_voice(voices, "Ana")
    assert qwen3_tts.reference_file("Ana") == path / "reference.wav"


def test_a_narration_starts_the_server_and_stops_it_after(tmp_path):
    with patch.object(qwen3_tts, "ensure_running", return_value=True) as start, \
            patch.object(qwen3_tts, "release", return_value=True) as stop, \
            patch.object(voice, "_openai_compatible_tts", return_value="made") as speak:
        made = voice.tts("Hello there.", "qwen3:Ana-Female", 1.0,
                         str(tmp_path / "out.mp3"))
    assert made is not None
    start.assert_called_once()
    stop.assert_called_once()
    args = speak.call_args.args
    assert args[0] == "qwen3-tts" and args[4] == "Ana"


def test_qwen_is_told_the_language_the_voice_speaks(voices, tmp_path):
    make_voice(voices, "Minha Voz", "Male", language="pt-BR")
    make_voice(voices, "Unknown", "Male")
    with patch.object(qwen3_tts, "ensure_running", return_value=True), \
            patch.object(qwen3_tts, "release"), \
            patch.object(voice, "_openai_compatible_tts", return_value="made") as speak:
        voice.tts("Olá.", "qwen3:Minha Voz-Male", 1.0, str(tmp_path / "a.mp3"))
        assert speak.call_args.kwargs["extra"] == {"language": "portuguese"}
        voice.tts("Hello.", "qwen3:Unknown-Male", 1.0, str(tmp_path / "b.mp3"))
        assert speak.call_args.kwargs["extra"] == {"language": "auto"}


def test_the_extra_fields_go_in_the_request(tmp_path):
    sent = {}

    def post(method, func, url, json=None, **kwargs):
        sent.update(json)
        raise RuntimeError("stop here")

    with patch.object(voice, "trace_http_call", side_effect=post):
        voice._openai_compatible_tts("qwen3-tts", "http://x/v1", "", "qwen3-tts", "Ana",
                                     "Olá.", 1.0, str(tmp_path / "o.mp3"),
                                     extra={"language": "portuguese"})
    assert sent["language"] == "portuguese" and sent["speed"] == 1.0


def test_a_preview_keeps_the_server_warm(tmp_path):
    with patch.object(qwen3_tts, "ensure_running", return_value=True), \
            patch.object(qwen3_tts, "release") as stop, \
            patch.object(voice, "_openai_compatible_tts", return_value="made"):
        voice.tts("Hello.", "qwen3:Ana-Female", 1.0, str(tmp_path / "o.mp3"),
                  keep_warm=True)
    stop.assert_not_called()


def test_nothing_is_recorded_when_the_server_cannot_start(tmp_path):
    with patch.object(qwen3_tts, "ensure_running", return_value=False), \
            patch.object(voice, "_openai_compatible_tts") as speak:
        assert voice.tts("Hello.", "qwen3:Ana", 1.0, str(tmp_path / "o.mp3")) is None
    speak.assert_not_called()


def test_the_server_is_stopped_even_when_the_recording_fails(tmp_path):
    with patch.object(qwen3_tts, "ensure_running", return_value=True), \
            patch.object(qwen3_tts, "release") as stop, \
            patch.object(voice, "_openai_compatible_tts", side_effect=RuntimeError("boom")):
        with pytest.raises(RuntimeError):
            voice.tts("Hello.", "qwen3:Ana", 1.0, str(tmp_path / "o.mp3"))
    stop.assert_called_once()


def test_a_remote_server_is_never_spawned():
    # The suite-wide fixture makes the server count as remote and not ready.
    with patch("subprocess.Popen") as spawn:
        assert qwen3_tts.ensure_running() is False
        assert qwen3_tts.release() is False
    spawn.assert_not_called()


def test_the_server_refusal_reaches_the_person():
    class Answer:
        status_code = 409
        reason = "Conflict"
        text = ""

        def json(self):
            return {"detail": "there is already a voice called 'Ana'"}

    with patch.object(qwen3_tts, "ensure_running", return_value=True), \
            patch("requests.request", return_value=Answer()):
        with pytest.raises(qwen3_tts.Qwen3Error, match="already a voice"):
            qwen3_tts.keep_draft("abcdef123456", "Ana", "Female")


# --------------------------------------------------------------------------
# The language a voice speaks
# --------------------------------------------------------------------------

@pytest.mark.parametrize("kept, expected", [
    ("pt-BR", "pt-BR"), ("pt-br", "pt-BR"),  # chosen
    ("pt", "pt"),                            # heard by Whisper
    ("portuguese", "pt"),                    # made before there was a choice
    ("auto", ""), ("", ""),
])
def test_the_language_kept_is_read_as_a_tag(kept, expected):
    assert qwen3_tts.voice_language({"language": kept}) == expected


def test_voices_are_listed_with_their_language_and_grouped_by_it(voices):
    make_voice(voices, "Ana", language="pt-BR")
    make_voice(voices, "Bob", "Male", language="english")
    make_voice(voices, "Cid", "Male")
    found = {v["name"]: (v["language"], v["language_label"]) for v in qwen3_tts.list_voices()}
    assert found == {"Ana": ("pt-BR", "Portuguese (Brazil)"), "Bob": ("en", "English"),
                     "Cid": ("", "")}
    # The script's language first, the ones not known last.
    assert voice.by_language(qwen3_tts.voice_names(), prefer="pt-BR") == [
        ("pt", ["qwen3:Ana-Female"]), ("en", ["qwen3:Bob-Male"]), ("", ["qwen3:Cid-Male"])]


def test_the_region_is_said_as_an_accent_unless_the_description_says_it():
    assert qwen3_tts.with_accent("A calm male narrator.", "pt-BR") == (
        "A calm male narrator. Speaks with a Brazilian Portuguese accent.")
    assert qwen3_tts.with_accent("A calm narrator from Brazil", "pt-BR") == (
        "A calm narrator from Brazil")
    assert qwen3_tts.with_accent("A calm narrator", "fr-FR") == "A calm narrator"


def test_a_described_voice_is_made_in_qwens_language_and_kept_as_the_region():
    with patch.object(qwen3_tts, "_ask") as ask:
        ask.return_value.json.return_value = {"draft": "abc", "seconds": 4.0}
        qwen3_tts.design_voice("A calm narrator", "Olá.", "pt-PT")
    assert ask.call_args.kwargs["json"] == {
        "description": "A calm narrator. Speaks with a European Portuguese accent, "
                       "from Portugal.",
        "text": "Olá.", "language": "portuguese", "locale": "pt-PT"}


def test_a_recording_tells_the_server_its_language():
    with patch.object(qwen3_tts, "_ask") as ask:
        ask.return_value.json.return_value = {
            "name": "Ana", "gender": "Female", "language": "pt-BR"}
        made = qwen3_tts.voice_from_recording("Ana", "Female", "a.wav", b"x", "", "pt-BR")
    assert ask.call_args.kwargs["data"]["language"] == "pt-BR"
    assert (made["id"], made["language_label"]) == ("qwen3:Ana-Female", "Portuguese (Brazil)")


def test_the_language_of_a_voice_can_be_changed(voices):
    make_voice(voices, "Ana", language="pt")
    changed = qwen3_tts.set_language("qwen3:ana-Female", "pt-BR")
    assert changed["language"] == "pt-BR"
    kept = json.loads((voices / "Ana" / "voice.json").read_text(encoding="utf-8"))
    assert kept["language"] == "pt-BR" and kept["transcript"] == "Hello there."
    with pytest.raises(qwen3_tts.Qwen3Error, match="not one of the languages"):
        qwen3_tts.set_language("Ana", "klingon")
