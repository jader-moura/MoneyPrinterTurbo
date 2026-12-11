"""A recording that says something other than its text is made again.

The model sometimes does not stop where the text ends: it repeats a word for
several seconds, or goes on until it is cut off minutes later. That shows as
a recording much longer than its text needs. So the length is limited from
the start, a recording that is too long is listened to, and one that does not
say its text is made again.

Nothing heavy is imported here, so the app's tests can read it.
"""

import re
from difflib import SequenceMatcher

#: Frames of sound the model writes for one second.
CODEC_HZ = 12
#: The model's own limit for one recording, in frames.
MODEL_MOST = 2048
#: Letters said in a second, about, in the languages offered.
LETTERS_A_SECOND = 15.0
#: How many times a recording is made before the best one is kept.
TRIES = 3
#: Whisper's code for each language name the model takes.
HEARD_AS = {
    "english": "en", "portuguese": "pt", "spanish": "es", "french": "fr",
    "german": "de", "italian": "it", "russian": "ru", "japanese": "ja",
    "korean": "ko", "chinese": "zh",
}


def words_of(text: str) -> list:
    return re.findall(r"[^\W_]+", (text or "").lower())


def as_a_sentence(text: str) -> str:
    """``text`` as the model is given it: begun with a capital and closed
    with a full stop when it ends on a letter. A line cut from the middle of
    a sentence ("e me diga nos comentários qual caso") made the model repeat
    its first word in most recordings; as a sentence it did not, measured."""
    text = " ".join((text or "").split())
    for at, letter in enumerate(text):
        if letter.isalpha():
            text = text[:at] + letter.upper() + text[at + 1:]
            break
        if letter.isdigit():
            break
    if text and text[-1].isalnum():
        text += "."
    return text


def expected_seconds(text: str) -> float:
    letters = len(" ".join((text or "").split()))
    return max(1.0, letters / LETTERS_A_SECOND)


def most_frames(text: str) -> int:
    """The longest the recording of ``text`` may be: three times what it
    needs, so slow speech fits and a recording that never ends is cut off in
    seconds, not minutes."""
    seconds = max(8.0, expected_seconds(text) * 3 + 4)
    return min(MODEL_MOST, int(seconds * CODEC_HZ))


def too_long(text: str, seconds: float) -> bool:
    """Longer than the text plausibly needs: worth listening to."""
    return seconds > expected_seconds(text) * 1.4 + 1.0


def says(text: str, heard: str) -> float:
    """How much of ``heard`` is ``text``, 0 to 1. Words said again and words
    never written both lower it."""
    wanted, got = words_of(text), words_of(heard)
    if not wanted or not got:
        return 0.0
    return SequenceMatcher(None, wanted, got, autojunk=False).ratio()


def faithful(text: str, heard: str) -> bool:
    wanted, got = words_of(text), words_of(heard)
    return says(text, heard) >= 0.7 and len(got) <= len(wanted) * 1.3 + 1


def best_take(text: str, make, hear, tries: int = TRIES, note=print):
    """``make(attempt)`` gives a recording and its seconds, ``attempt`` from 1;
    ``hear(recording)`` gives the words in it. The first recording of a
    believable length is returned
    unheard. A longer one is heard, and made again when it does not say the
    text; after ``tries`` the one closest to the text is returned."""
    kept, kept_score = None, -1.0
    for attempt in range(1, max(1, tries) + 1):
        recording, seconds = make(attempt)
        if not too_long(text, seconds):
            return recording
        heard = hear(recording)
        if faithful(text, heard):
            return recording
        score = says(text, heard)
        note(f"take {attempt} is {seconds:.1f}s for a text of about "
             f"{expected_seconds(text):.1f}s and does not say it "
             f"({score:.0%} alike); making it again")
        if score > kept_score:
            kept, kept_score = recording, score
    return kept
