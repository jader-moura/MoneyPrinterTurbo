# Qwen3-TTS narration server

Narration with [Qwen3-TTS](https://github.com/QwenLM/Qwen3-TTS) on this computer,
in voices made in the editor's **Voices** window: from a recording of someone
speaking (a file, or recorded there with the microphone), or from a description
of how the voice should sound.

Recording with the microphone works only when the editor is opened at
`http://localhost` or `127.0.0.1`: browsers allow the microphone only on a secure
address, and the computer's network address (`http://192.168…`) is not one.

The app starts `server.py` when a narration or a voice needs it and stops it
after a video's narration (see `app/services/qwen3_tts.py`). After a preview it
stays up for `idle_exit` seconds and then exits on its own. One model is on the
graphics card at a time, about 4.5 GB.

## Setup (once)

```sh
cd local_services/qwen3tts
uv venv --python 3.12 .venv
uv pip install --python .venv/Scripts/python.exe torch torchaudio --index-url https://download.pytorch.org/whl/cu128
uv pip install --python .venv/Scripts/python.exe qwen-tts soundfile faster-whisper librosa fastapi "uvicorn[standard]" python-multipart
```

`ffmpeg` must be on PATH. The models (Base for reading, VoiceDesign for making
voices from a description, about 4 GB each) download from Hugging Face on
first use.

## Where things are

- `voices/<name>/`: `reference.wav` (at most 15 s) and `voice.json` (what it
  says, gender, how it was made). Not committed.
- `outputs/drafts/`: tries of described voices, kept a day.
- `storage/logs/qwen3tts.log`: the server's log when the app starts it.
- `ab_test.py`, `chatterbox_lines.py`: the listening test against Chatterbox.

## Settings (optional, `[qwen3_tts]` in config.toml)

```toml
[qwen3_tts]
base_url = "http://127.0.0.1:4125/v1"
idle_exit = 180       # seconds before an idle server exits; 0 never
start_timeout = 300
timeout = 900         # one request; Qwen records about 3x slower than real time here
```
