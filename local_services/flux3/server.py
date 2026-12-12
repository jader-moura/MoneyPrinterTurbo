"""A small image server for FLUX 3 Image Klein (the distilled, 16-step model).

It is apart from `local_services/genserver` because FLUX 3 needs a diffusers
that only runs on Python 3.11 or newer, and that server's environment is 3.10.

    local_services/flux3/.venv/Scripts/python local_services/flux3/server.py

Routes (the same shapes the app already speaks to the other server):

    GET  /health                  {"ok", "resident", "generating", "models"}
    GET  /prompts                 Black Forest Labs' prompt-upsampler instructions
    POST /v1/images/generations   {"prompt", "size": "WxH", "image"?, "steps"?, "seed"?}
    POST /unload                  drop the model (card and host memory)

The model takes full scene captions, not short prompts. Its own prompt
upsampler is a 19 GB model that does not fit beside it here, so this server
draws the prompt exactly as it arrives: the app has its language model write
the caption first, with the instructions `/prompts` returns.

One picture at a time. The model is loaded by the first picture and stays
until `/unload`; the app asks for that before it draws with the other server,
because the two do not fit in this machine's memory together.

The model lives in a child process, and `/unload` ends that process. Dropping
the pipeline inside one process was measured to leave 28 GB of commit charge
held, and the other image server then crashed loading its own model; a
process that has exited holds nothing.
"""

import base64
import io
import json
import multiprocessing
import os
import sys
import threading
import time
import traceback
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

# An old token in the user's environment is invalid and takes priority over
# the saved sign-in; the model's repository needs the sign-in.
os.environ.pop("HF_TOKEN", None)
os.environ.pop("HUGGING_FACE_HUB_TOKEN", None)

HOST = os.environ.get("FLUX3_HOST", "127.0.0.1")
PORT = int(os.environ.get("FLUX3_PORT", "8731"))
REPO = "black-forest-labs/flux-3-image-klein"
PROMPTS_REPO = "black-forest-labs/flux-3-image-klein-pup"
MODEL_ID = "flux3-klein"
STEPS = 16
MAX_STEPS = 16
MIN_STEPS = 4
#: What is painted: a requested size is snapped to the one closest in shape,
#: as the other image server does (the app asks for 1536x1024 to mean "wide").
SIZES = ((1536, 864), (864, 1536), (1024, 1024))
MAX_IMAGE_BYTES = 16 * 1024 * 1024
MAX_BODY_BYTES = 64 * 1024 * 1024

_LOCK = threading.Lock()
_STATE = {"worker": None, "pipe": None, "generating": None}


class BadRequest(ValueError):
    pass


class Busy(Exception):
    pass


def _worker(link) -> None:
    """The child: loads the model once, then draws what it is sent."""
    import torch
    from diffusers import ComponentsManager, ModularPipeline

    pipe = None
    while True:
        try:
            job = link.recv()
        except EOFError:
            return
        try:
            if not torch.cuda.is_available():
                raise RuntimeError("no usable CUDA device")
            if pipe is None:
                started = time.time()
                blocks = ModularPipeline.from_pretrained(REPO).blocks
                blocks.sub_blocks.pop("prompt_upsampler")
                manager = ComponentsManager()
                pipe = blocks.init_pipeline(REPO, components_manager=manager)
                pipe.load_components(
                    dtype={"vae": torch.float32, "default": torch.bfloat16})
                manager.enable_auto_cpu_offload(device="cuda")
                print(f"  loaded {MODEL_ID} in {time.time() - started:.0f} s",
                      file=sys.stderr, flush=True)
            wanted = {
                "prompt": job["prompt"],
                "width": job["width"],
                "height": job["height"],
                "num_inference_steps": job["steps"],
                "generator": torch.Generator().manual_seed(job["seed"]),
                "output": "images",
            }
            if job.get("image"):
                from PIL import Image

                wanted["image"] = Image.open(io.BytesIO(job["image"])).convert("RGB")
            image = pipe(**wanted)[0]
            out = io.BytesIO()
            image.save(out, format="PNG")
            link.send({"png": out.getvalue(), "width": image.width,
                       "height": image.height})
        except Exception as err:  # noqa: BLE001 - reported to the parent
            traceback.print_exc()
            link.send({"error": f"{type(err).__name__}: {err}"})


def _stop_worker() -> bool:
    worker, _STATE["worker"], _STATE["pipe"] = _STATE["worker"], None, None
    if worker is None:
        return False
    process, link = worker
    link.close()
    process.terminate()
    process.join(30)
    if process.is_alive():
        process.kill()
        process.join(10)
    return True


def _draw(job: dict) -> dict:
    """Called with the lock held."""
    worker = _STATE["worker"]
    if worker is None or not worker[0].is_alive():
        _stop_worker()
        ours, theirs = multiprocessing.Pipe()
        process = multiprocessing.Process(target=_worker, args=(theirs,), daemon=True)
        process.start()
        theirs.close()
        worker = _STATE["worker"] = (process, ours)
    process, link = worker
    link.send(job)
    while not link.poll(1.0):
        if not process.is_alive():
            _stop_worker()
            raise RuntimeError(
                "the model's process ended while drawing (out of memory is the "
                "usual reason: is the other image server still holding a model?)")
    try:
        answer = link.recv()
    except EOFError:
        _stop_worker()
        raise RuntimeError("the model's process ended while drawing") from None
    if "error" in answer:
        raise RuntimeError(answer["error"])
    _STATE["pipe"] = True
    return answer


def unload() -> dict:
    if not _LOCK.acquire(timeout=2.0):
        raise Busy("a picture is being drawn; the model is not dropped while it is")
    try:
        return {"resident": None, "unloaded": MODEL_ID if _stop_worker() else None}
    finally:
        _LOCK.release()


def _size(value) -> "tuple[int, int]":
    text = str(value or "1024x1024").lower().strip()
    try:
        width, height = (int(part) for part in text.split("x"))
    except Exception:
        raise BadRequest(f'size must look like "1536x864", not "{text}"') from None
    if width <= 0 or height <= 0:
        raise BadRequest(f'size must look like "1536x864", not "{text}"')
    if (width, height) in SIZES:
        return width, height
    return min(SIZES, key=lambda size: abs(size[0] / size[1] - width / height))


def _picture(value) -> bytes:
    from PIL import Image

    text = str(value)
    if text.startswith("data:"):
        text = text.split(",", 1)[-1]
    try:
        raw = base64.b64decode(text, validate=False)
    except Exception:
        raise BadRequest("image is not base64") from None
    if not raw or len(raw) > MAX_IMAGE_BYTES:
        raise BadRequest("image is empty or larger than 16 MB")
    try:
        Image.open(io.BytesIO(raw)).verify()
    except Exception:
        raise BadRequest("image is not a picture this server can read") from None
    return raw


def images(body: dict) -> dict:
    prompt = str(body.get("prompt") or "").strip()
    if not prompt:
        raise BadRequest("prompt is empty: there is nothing to draw")
    width, height = _size(body.get("size"))
    try:
        steps = int(body.get("steps") or STEPS)
        seed = body.get("seed")
        seed = int(seed) if seed is not None else int.from_bytes(os.urandom(4), "big")
    except Exception:
        raise BadRequest("steps and seed must be numbers") from None
    steps = max(MIN_STEPS, min(MAX_STEPS, steps))
    source = _picture(body["image"]) if body.get("image") else None

    if not _LOCK.acquire(timeout=2.0):
        raise Busy("another picture is being drawn; this server draws one at a time")
    try:
        _STATE["generating"] = prompt[:80]
        started = time.time()
        answer = _draw({"prompt": prompt, "width": width, "height": height,
                        "steps": steps, "seed": seed, "image": source})
        print(
            f"  drew {answer['width']}x{answer['height']} in "
            f"{time.time() - started:.0f} s"
            f"{' from a picture' if source is not None else ''}",
            file=sys.stderr,
        )
        return {
            "created": int(time.time()),
            "data": [{"b64_json": base64.b64encode(answer["png"]).decode("ascii"),
                      "revised_prompt": prompt}],
            "size": f"{answer['width']}x{answer['height']}",
            "seed": seed,
        }
    finally:
        _STATE["generating"] = None
        _LOCK.release()


def prompts() -> dict:
    from huggingface_hub import hf_hub_download

    path = hf_hub_download(PROMPTS_REPO, "system_prompts.json")
    with open(path, encoding="utf-8") as handle:
        return json.load(handle)


def health() -> dict:
    return {
        "ok": True,
        "models": [MODEL_ID],
        "resident": MODEL_ID if _STATE["pipe"] else None,
        "generating": _STATE["generating"],
    }


class Handler(BaseHTTPRequestHandler):
    server_version = "flux3-server/1.0"

    def log_message(self, fmt, *args):
        sys.stderr.write(f"  {self.command} {self.path} {fmt % args}\n")

    def _send(self, status: int, payload: dict) -> None:
        body = json.dumps(payload).encode("utf8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _body(self) -> dict:
        length = int(self.headers.get("Content-Length") or 0)
        if length > MAX_BODY_BYTES:
            raise BadRequest("the request is too large")
        if not length:
            return {}
        try:
            value = json.loads(self.rfile.read(length).decode("utf8"))
        except Exception:
            raise BadRequest("the body is not JSON") from None
        if not isinstance(value, dict):
            raise BadRequest("the body must be a JSON object")
        return value

    def _handle(self, work) -> None:
        try:
            self._send(200, work())
        except BadRequest as err:
            self._send(422, {"error": {"message": str(err)}})
        except Busy as err:
            self._send(503, {"error": str(err)})
        except Exception as err:  # noqa: BLE001 - reported to the caller
            traceback.print_exc()
            self._send(500, {"error": f"{type(err).__name__}: {err}"})

    def do_GET(self):  # noqa: N802 - http.server's name
        path = self.path.split("?")[0].rstrip("/") or "/"
        if path == "/health":
            self._handle(health)
        elif path == "/prompts":
            self._handle(prompts)
        elif path == "/v1/models":
            self._handle(lambda: {"object": "list",
                                  "data": [{"id": MODEL_ID, "object": "model"}]})
        else:
            self._send(404, {"error": f"No route {path}."})

    def do_POST(self):  # noqa: N802 - http.server's name
        path = self.path.split("?")[0].rstrip("/") or "/"
        if path == "/v1/images/generations":
            self._handle(lambda: images(self._body()))
        elif path == "/unload":
            self._handle(unload)
        else:
            self._send(404, {"error": f"No route {path}."})


def main() -> int:
    server = ThreadingHTTPServer((HOST, PORT), Handler)
    print(f"flux3 server on http://{HOST}:{PORT} (model loads with the first picture)",
          file=sys.stderr)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        _stop_worker()
    return 0


if __name__ == "__main__":
    sys.exit(main())
