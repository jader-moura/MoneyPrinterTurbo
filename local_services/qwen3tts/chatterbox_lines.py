"""The same lines as ab_test.py, read by the running Chatterbox containers,
for comparison. English from :4123; Portuguese from the multilingual :4124
with its Olivia-pt voice (no Adrian-pt is registered).

    .venv/Scripts/python.exe chatterbox_lines.py en   # with docreel-chatterbox running
    .venv/Scripts/python.exe chatterbox_lines.py pt   # with docreel-chatterbox-multilingual running
"""

import sys
import time
from pathlib import Path

import requests

from ab_test import LINES, OUT

lang = sys.argv[1]
port, voices = (4123, {"Olivia": "Olivia", "Adrian": "Adrian"}) if lang == "en" else (4124, {"Olivia": "Olivia-pt"})
deadline = time.monotonic() + 600
while time.monotonic() < deadline:
    try:
        if requests.get(f"http://127.0.0.1:{port}/health", timeout=3).json().get("status") == "healthy":
            break
    except (requests.RequestException, ValueError):
        pass
    time.sleep(3)
for name, voice in voices.items():
    for n, line in enumerate(LINES[lang], 1):
        t = time.monotonic()
        r = requests.post(f"http://127.0.0.1:{port}/v1/audio/speech",
                          json={"model": "chatterbox", "input": line, "voice": voice,
                                "response_format": "wav"}, timeout=600)
        r.raise_for_status()
        path = OUT / f"chatterbox-{name}-{lang}-{n}.wav"
        path.write_bytes(r.content)
        print(f"{path.name} in {time.monotonic() - t:.1f}s")
