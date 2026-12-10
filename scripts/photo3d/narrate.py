"""Record a short's narration and time each word by listening to it.

usage: python scripts/photo3d/narrate.py <folder> <voice> [rate]
<folder> holds script.txt; vo.mp3 and words.json are written beside it.
"""
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from app.services import voice  # noqa: E402


def main(folder: str, voice_name: str, rate: float = 1.0) -> None:
    home = Path(folder)
    text = " ".join((home / "script.txt").read_text(encoding="utf-8").split())
    spoken = home / "vo.mp3"
    if not spoken.exists():
        if voice.tts(text, voice_name, rate, str(spoken)) is None or not spoken.exists():
            raise SystemExit("the narration was not recorded")
    from faster_whisper import WhisperModel

    model = WhisperModel("small.en", device="cpu", compute_type="int8")
    segments, _ = model.transcribe(str(spoken), word_timestamps=True, language="en",
                                   initial_prompt=text)
    words = [{"w": w.word.strip(), "t0": round(w.start, 3), "t1": round(w.end, 3)}
             for s in segments for w in s.words]
    (home / "words.json").write_text(json.dumps(words, indent=1), encoding="utf-8")
    print(len(words), "words, ends at", words[-1]["t1"])


if __name__ == "__main__":
    main(sys.argv[1], sys.argv[2], float(sys.argv[3]) if len(sys.argv) > 3 else 1.0)
