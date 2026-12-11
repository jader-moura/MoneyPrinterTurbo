"""A Qwen3-TTS recording that does not say its text is made again.

The model sometimes repeats a word for seconds, or never stops: one changed
narration line came out 6.7s long for 3s of words, and the next try ran for
fifteen minutes until it was cut off.
"""

import importlib.util
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
_spec = importlib.util.spec_from_file_location(
    "qwen3_takes", ROOT / "local_services" / "qwen3tts" / "takes.py")
takes = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(takes)

LINE = "e me diga nos comentários qual caso histórico bizarro"
BABBLE = "e e e e e e e e e e e me diga nos comentários"


class TestHowLongARecordingMayBe:
    def test_a_short_line_is_cut_off_within_seconds(self):
        seconds = takes.most_frames(LINE) / takes.CODEC_HZ
        assert 8 <= seconds <= 20

    def test_a_long_text_keeps_the_models_own_limit(self):
        assert takes.most_frames("palavra " * 2000) == takes.MODEL_MOST

    def test_the_takes_that_happened(self):
        assert not takes.too_long(LINE, 3.1) and not takes.too_long(LINE, 3.62)
        assert takes.too_long(LINE, 6.68)


class TestWhatItSays:
    def test_the_same_words_whatever_the_punctuation(self):
        assert takes.faithful(LINE, "E me diga, nos comentários, qual caso histórico bizarro.")

    def test_a_misheard_word_is_let_through(self):
        assert takes.faithful(LINE, "e me diga nos comentários qual caso histórico bizarra")

    def test_a_word_said_again_and_again_is_not(self):
        assert not takes.faithful(LINE, BABBLE)

    def test_silence_is_not(self):
        assert not takes.faithful(LINE, "")


class TestMakingItAgain:
    def takes_of(self, *made):
        left, heard = list(made), []
        return (lambda attempt: left.pop(0)), (lambda r: heard.append(r) or r), heard

    def test_a_believable_take_is_kept_without_listening(self):
        make, hear, heard = self.takes_of((LINE, 3.2))
        assert takes.best_take(LINE, make, hear, note=lambda _: None) == LINE
        assert heard == []

    def test_a_take_that_repeats_a_word_is_made_again(self):
        make, hear, heard = self.takes_of((BABBLE, 6.68), (LINE, 3.4))
        assert takes.best_take(LINE, make, hear, note=lambda _: None) == LINE
        assert heard == [BABBLE]

    def test_a_slow_take_that_says_the_text_is_kept(self):
        make, hear, _ = self.takes_of((LINE, 6.5), ("never", 1.0))
        assert takes.best_take(LINE, make, hear, note=lambda _: None) == LINE

    def test_after_three_the_closest_is_kept_and_it_stops(self):
        nearly = "e e e e me diga nos comentários"
        make, hear, heard = self.takes_of((BABBLE, 9.0), (nearly, 7.0), (BABBLE, 9.0), (LINE, 3.0))
        said = []
        assert takes.best_take(LINE, make, hear, note=said.append) == nearly
        assert len(heard) == 3 and len(said) == 3


class TestTheLineAsASentence:
    @pytest.mark.parametrize("line, given", [
        (LINE, "E me diga nos comentários qual caso histórico bizarro."),
        ("de joelhos,", "De joelhos,"),
        ("Ele orou.", "Ele orou."),
        ("  o que   aconteceu? ", "O que aconteceu?"),
        ("«era ele»", "«Era ele»"),
        ("3 vezes por dia", "3 vezes por dia."),
        ("", ""),
    ])
    def test_a_capital_first_and_a_full_stop_after_a_letter(self, line, given):
        assert takes.as_a_sentence(line) == given

    def test_made_again_it_is_given_whole(self):
        attempts = []

        def make(attempt):
            attempts.append(attempt)
            return (BABBLE, 9.0) if attempt == 1 else (LINE, 3.3)

        assert takes.best_take(LINE, make, lambda r: r, note=lambda _: None) == LINE
        assert attempts == [1, 2]


def test_the_server_limits_and_checks_every_narration():
    server = (ROOT / "local_services" / "qwen3tts" / "server.py").read_text(encoding="utf-8")
    assert "text = takes.as_a_sentence(body.input)" in server
    assert "non_streaming_mode=attempt > 1" in server
    server = (ROOT / "local_services" / "qwen3tts" / "server.py").read_text(encoding="utf-8")
    assert "max_new_tokens=takes.most_frames(text)" in server
    assert "takes.best_take(" in server
