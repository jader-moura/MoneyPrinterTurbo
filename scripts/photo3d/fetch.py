"""Download a list of files: python fetch.py <folder> <name>=<url> ..."""
import sys
import urllib.request
from pathlib import Path

home = Path(sys.argv[1])
for pair in sys.argv[2:]:
    name, url = pair.split("=", 1)
    target = home / name
    if target.exists() and target.stat().st_size > 10000:
        print("have", name, target.stat().st_size)
        continue
    try:
        request = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(request, timeout=40) as answer:
            target.write_bytes(answer.read())
        print("ok", name, target.stat().st_size)
    except Exception as error:  # noqa: BLE001
        print("FAILED", name, error)
