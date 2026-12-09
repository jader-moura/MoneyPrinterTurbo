"""Listen test: Qwen3-TTS 1.7B Base cloning the same voices Chatterbox uses.

Run with this folder's venv:
    .venv/Scripts/python.exe ab_test.py
Writes outputs/qwen-<voice>-<lang>-<n>.wav and prints the seconds each took.
"""

import json
import sys
import time
from pathlib import Path

import soundfile as sf
import torch

HERE = Path(__file__).parent
OUT = HERE / "outputs"
OUT.mkdir(exist_ok=True)

LINES = {
    "en": [
        "In the winter of 1971, a man boarded a plane in Portland with a briefcase, "
        "a pair of sunglasses, and a plan no one had ever tried before.",
        "Forty minutes later, he was gone. And to this day, nobody knows his real name.",
    ],
    "pt": [
        "No inverno de 1971, um homem embarcou num avião em Portland com uma maleta, "
        "um par de óculos escuros e um plano que ninguém jamais tinha tentado.",
        "Quarenta minutos depois, ele tinha desaparecido. E até hoje, ninguém sabe o seu verdadeiro nome.",
    ],
}
LANG_NAME = {"en": "English", "pt": "Portuguese"}
VOICES = ["Olivia", "Adrian"]


def transcripts() -> dict:
    """What each reference sample says: the cloning mode that copies a voice
    best (ICL) needs it."""
    cache = HERE / "samples" / "transcripts.json"
    if cache.exists():
        return json.loads(cache.read_text(encoding="utf-8"))
    from faster_whisper import WhisperModel

    whisper = WhisperModel("small", device="cpu", compute_type="int8")
    found = {}
    for name in VOICES:
        # Decoded here: faster-whisper's own decoder breaks on the av this venv has.
        import librosa

        audio, _ = librosa.load(str(HERE / "samples" / f"{name}.wav"), sr=16000)
        segments, _ = whisper.transcribe(audio, language="en")
        found[name] = " ".join(s.text.strip() for s in segments)
        print(f"{name}: {found[name]}")
    cache.write_text(json.dumps(found, indent=2, ensure_ascii=False), encoding="utf-8")
    return found


def main() -> None:
    texts = transcripts()
    from qwen_tts import Qwen3TTSModel

    t = time.monotonic()
    model = Qwen3TTSModel.from_pretrained(
        "Qwen/Qwen3-TTS-12Hz-1.7B-Base",
        device_map="cuda:0",
        dtype=torch.bfloat16,
        attn_implementation="sdpa",
    )
    print(f"loaded in {time.monotonic() - t:.0f}s, "
          f"VRAM {torch.cuda.max_memory_allocated() / 2**30:.1f} GB")
    print("languages:", model.get_supported_languages())

    for name in VOICES:
        prompt = model.create_voice_clone_prompt(
            ref_audio=str(HERE / "samples" / f"{name}.wav"), ref_text=texts[name]
        )
        for lang, lines in LINES.items():
            for n, line in enumerate(lines, 1):
                t = time.monotonic()
                wavs, sr = model.generate_voice_clone(
                    text=line, language=LANG_NAME[lang], voice_clone_prompt=prompt
                )
                took = time.monotonic() - t
                path = OUT / f"qwen-{name}-{lang}-{n}.wav"
                sf.write(path, wavs[0], sr)
                print(f"{path.name}: {len(wavs[0]) / sr:.1f}s of audio in {took:.1f}s")
    print(f"peak VRAM {torch.cuda.max_memory_allocated() / 2**30:.1f} GB")


if __name__ == "__main__":
    sys.exit(main())
