"""The local Z-Image-Turbo sidecar, over real HTTP, with no GPU.

Mirrors `test_local_image_server.py`: the actual request handler runs on a
real socket and the only things replaced are the parts that need a card — the
diffusers pipeline and torch's cuda namespace. The point is the contract
`video_source = "openai_image"` depends on, so these tests assert status
codes and the `data[].b64_json` shape rather than anything about the model.

    python -m pytest test/services/test_genserver.py
"""

import base64
import importlib.util
import io
import sys
import threading
from http.server import ThreadingHTTPServer
from pathlib import Path

import pytest
import requests
from PIL import Image

SERVER_DIR = Path(__file__).resolve().parents[2] / "local_services" / "genserver"
# The sidecar imports `registry` as a top-level module from its own folder, the
# way it does when run as a script.
sys.path.insert(0, str(SERVER_DIR))
_spec = importlib.util.spec_from_file_location("genserver_server", SERVER_DIR / "server.py")
srv = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = srv
_spec.loader.exec_module(srv)

MB = 1024 * 1024


class FakeCuda:
    """Just enough of `torch.cuda` for the server's bookkeeping."""

    def __init__(self):
        self.emptied = 0

    def is_available(self):
        return True

    def empty_cache(self):
        self.emptied += 1

    def ipc_collect(self):
        pass

    def reset_peak_memory_stats(self):
        pass

    def max_memory_allocated(self):
        return 11_000 * MB

    def mem_get_info(self):
        return 4_000 * MB, 16_311 * MB

    def get_device_capability(self, index=0):
        return 12, 0

    def get_device_name(self, index=0):
        return "Stand-in card"

    def get_arch_list(self):
        return ["sm_120"]


class FakeGenerator:
    def __init__(self, device):
        self.device = device
        self.seed = None

    def manual_seed(self, seed):
        self.seed = seed
        return self


class FakeTorchVersion:
    cuda = "12.8"


class FakeTorch:
    bfloat16 = "bfloat16"
    __version__ = "2.9.0+stand-in"
    version = FakeTorchVersion()
    Generator = FakeGenerator

    def __init__(self):
        self.cuda = FakeCuda()


class FakePipe:
    """Records what it was asked to paint and returns a tiny image."""

    def __init__(self):
        self.calls = []

    def __call__(self, **kwargs):
        self.calls.append(kwargs)
        image = Image.new("RGB", (8, 8), (20, 30, 40))
        return type("Result", (), {"images": [image]})()


class FakeOllama:
    """Stands in for ollama's /api/ps and /api/generate."""

    def __init__(self, models=()):
        self.models = list(models)
        self.unloaded = []

    def get(self, url, timeout=None):
        assert url.endswith("/api/ps")
        models = [{"name": name} for name in self.models]
        return type("Resp", (), {"json": lambda _self: {"models": models}})()

    def post(self, url, json=None, timeout=None):
        assert url.endswith("/api/generate") and json["keep_alive"] == 0
        self.models.remove(json["model"])
        self.unloaded.append(json["model"])


class Harness:
    def __init__(self, base_url, pipe, ollama, loads):
        self.base_url = base_url
        self.pipe = pipe
        self.ollama = ollama
        self.loads = loads

    @property
    def painted(self):
        """The sizes painted, in order."""
        return [(c["width"], c["height"]) for c in self.pipe.calls]

    def post(self, path, **body):
        return requests.post(f"{self.base_url}{path}", json=body, timeout=30)

    def get(self, path):
        return requests.get(f"{self.base_url}{path}", timeout=30)

    def image(self, **body):
        body.setdefault("prompt", "a forge at night")
        return self.post("/v1/images/generations", **body)


@pytest.fixture
def server(monkeypatch):
    pipe = FakePipe()
    ollama = FakeOllama()
    loads = []

    def fake_load(spec, offload):
        loads.append((spec.id, offload))
        srv.RESIDENT.pipe = pipe
        srv.RESIDENT.model_id = spec.id
        return {"resident": spec.id, "seconds": 0.0, "offload": offload}

    # 模块级的"显卡丢了"状态不能从一条测试漏到下一条。
    monkeypatch.setattr(srv, "LOST", None)
    monkeypatch.setattr(srv, "BLOATED", None)
    monkeypatch.setattr(srv, "NOTED", None)
    # 内存余量也必须是固定的：这台机器此刻 commit 还剩多少，不能决定
    # 测试过不过。真的量在 TestTheCommitChargeGuard 里单独考。
    monkeypatch.setattr(srv, "own_commit_mb", lambda: 2 * 1024)
    monkeypatch.setattr(
        srv, "machine_commit_mb", lambda: (20 * 1024, 80 * 1024)
    )
    monkeypatch.setattr(srv, "torch", FakeTorch())
    monkeypatch.setattr(srv, "TORCH_IMPORT_ERROR", None)
    monkeypatch.setattr(srv, "requests", ollama)
    monkeypatch.setattr(srv, "OLLAMA_UNLOAD_TIMEOUT", 1.0)
    monkeypatch.setattr(srv, "IDLE_SECONDS", 0.0)
    monkeypatch.setattr(srv.RESIDENT, "load", fake_load)
    monkeypatch.setattr(srv.RESIDENT, "pipe", None)
    monkeypatch.setattr(srv.RESIDENT, "model_id", None)

    httpd = ThreadingHTTPServer(("127.0.0.1", 0), srv.Handler)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    try:
        yield Harness(f"http://127.0.0.1:{httpd.server_address[1]}", pipe, ollama, loads)
    finally:
        httpd.shutdown()
        httpd.server_close()
        thread.join(timeout=5)


# --- the size contract -----------------------------------------------------


@pytest.mark.parametrize(
    "size", ["1024x0", "0x1024", "-1x1024", "1024", "axb", "1024x1536x2", "x", "1024 x 768"]
)
def test_invalid_size_is_rejected(server, size):
    response = server.image(size=size)
    assert response.status_code == 422
    assert "WIDTHxHEIGHT" in response.json()["error"]["message"]
    assert server.painted == []


@pytest.mark.parametrize(
    "size, expected",
    [
        # MoneyPrinterTurbo's own defaults, when openai_image_size is empty.
        ("1536x1024", (1536, 864)),
        ("1024x1536", (864, 1536)),
        ("1024x1024", (1024, 1024)),
        # Raw video resolutions, which is what a hand-written config tends to
        # carry. Both are exactly 16:9 and 9:16.
        ("1920x1080", (1536, 864)),
        ("1080x1920", (864, 1536)),
        # Sizes the registry declares are painted as asked.
        ("1536x864", (1536, 864)),
        ("864x1536", (864, 1536)),
        ("720x1280", (720, 1280)),
        # No size at all: the entry's first declared size.
        ("auto", (1536, 864)),
        ("", (1536, 864)),
        (None, (1536, 864)),
    ],
)
def test_size_snaps_to_a_declared_size(server, size, expected):
    response = server.image(size=size)
    assert response.status_code == 200
    assert server.painted == [expected]
    assert response.json()["size"] == f"{expected[0]}x{expected[1]}"


def test_a_portrait_request_is_not_painted_square(server):
    """The reason the registry gained transposed sizes.

    Without them the nearest declared ratio to 9:16 was 1:1, and a 9:16 video
    got square pictures.
    """
    assert server.image(size="1080x1920").status_code == 200
    width, height = server.painted[0]
    assert width < height
    assert abs((width / height) - (9 / 16)) < 0.05


# --- the response contract -------------------------------------------------


def test_response_carries_a_decodable_png(server):
    response = server.image(size="1024x1024")
    assert response.status_code == 200
    body = response.json()
    assert isinstance(body["created"], int)
    assert len(body["data"]) == 1

    raw = base64.b64decode(body["data"][0]["b64_json"])
    with Image.open(io.BytesIO(raw)) as image:
        assert image.format == "PNG"


def test_registry_settings_reach_the_pipeline(server):
    """Z-Image-Turbo is distilled: 9 steps at guidance 0, from the registry."""
    assert server.image().status_code == 200
    call = server.pipe.calls[0]
    assert call["num_inference_steps"] == 9
    assert call["guidance_scale"] == 0.0
    # Distilled means no classifier-free guidance, so a negative prompt would
    # be ignored; the route must not invent one.
    assert "negative_prompt" not in call
    assert call["prompt"] == "a forge at night"


def test_the_declared_model_is_loaded_with_offload(server):
    assert server.image().status_code == 200
    # offload=True is the only way Z-Image runs on a 16 GB card.
    assert server.loads == [("zimage-turbo", True)]


def test_a_second_request_reuses_the_resident_model(server):
    assert server.image().status_code == 200
    assert server.image().status_code == 200
    assert len(server.loads) == 1
    assert len(server.pipe.calls) == 2


@pytest.mark.parametrize("count", [2, 3])
def test_n_paints_that_many_distinct_images(server, count):
    response = server.image(n=count, seed=7)
    assert response.status_code == 200
    assert len(response.json()["data"]) == count
    assert len(server.pipe.calls) == count
    seeds = [call["generator"].seed for call in server.pipe.calls]
    assert seeds == [7 + i for i in range(count)]


@pytest.mark.parametrize("count", [0, -1, 5, "many"])
def test_n_out_of_range_is_rejected(server, count):
    assert server.image(n=count).status_code == 422
    assert server.painted == []


def test_empty_prompt_is_rejected(server):
    assert server.image(prompt="   ").status_code == 422
    assert server.painted == []


def test_unknown_model_is_rejected_as_a_bad_field(server):
    response = server.image(model="stable-diffusion-xl")
    # 422, not the native 404: to an OpenAI client this is a field it got wrong.
    assert response.status_code == 422
    assert "zimage-turbo" in response.json()["error"]["message"]
    assert server.painted == []


def test_a_url_response_format_is_refused_rather_than_faked(server):
    response = server.image(response_format="url")
    assert response.status_code == 422
    assert "b64_json" in response.json()["error"]["message"]


def test_malformed_json_is_rejected(server):
    response = requests.post(
        f"{server.base_url}/v1/images/generations",
        data=b"{not json",
        headers={"Content-Type": "application/json"},
        timeout=30,
    )
    assert response.status_code == 422


# --- sharing the card with ollama ------------------------------------------


def test_ollama_is_unloaded_before_every_image(server):
    server.ollama.models = ["qwen3:14b"]
    assert server.image().status_code == 200

    # Ollama loads again between two requests.
    server.ollama.models = ["qwen3:14b"]
    assert server.image().status_code == 200

    assert server.ollama.unloaded == ["qwen3:14b", "qwen3:14b"]


def test_image_painted_when_ollama_is_not_running(server, monkeypatch):
    def refuse(url, timeout=None):
        raise requests.ConnectionError("connection refused")

    monkeypatch.setattr(server.ollama, "get", refuse)
    assert server.image().status_code == 200
    assert len(server.painted) == 1


def test_image_painted_when_ollama_will_not_unload(server, monkeypatch):
    server.ollama.models = ["qwen3:14b"]
    monkeypatch.setattr(server.ollama, "post", lambda url, json=None, timeout=None: None)
    monkeypatch.setattr(srv, "OLLAMA_UNLOAD_TIMEOUT", 0.3)
    assert server.image().status_code == 200
    assert len(server.painted) == 1


def test_ollama_is_left_alone_when_turned_off(server, monkeypatch):
    monkeypatch.setenv("GEN_UNLOAD_OLLAMA", "0")
    server.ollama.models = ["qwen3:14b"]
    assert server.image().status_code == 200
    assert server.ollama.unloaded == []


# --- the idle unload -------------------------------------------------------


def test_idle_unload_is_off_by_default():
    """Reloading Z-Image re-reads 24.6 GB from disk; opt in, do not inherit."""
    assert srv.IDLE_SECONDS == 0.0


def test_idle_unload_drops_the_resident_model(server, monkeypatch):
    assert server.image().status_code == 200
    assert srv.RESIDENT.model_id == "zimage-turbo"

    monkeypatch.setattr(srv, "IDLE_SECONDS", 0.0)
    assert srv.unload_if_idle() is False  # 0 means off, not "immediately"

    monkeypatch.setattr(srv, "IDLE_SECONDS", 0.01)
    monkeypatch.setattr(srv, "LAST_USED", 0.0)
    assert srv.unload_if_idle() is True
    assert srv.RESIDENT.model_id is None

    # And the next request loads it again.
    assert server.image().status_code == 200
    assert len(server.loads) == 2


def test_idle_unload_leaves_an_idle_server_alone(server, monkeypatch):
    monkeypatch.setattr(srv, "IDLE_SECONDS", 3600.0)
    assert srv.unload_if_idle() is False


# --- the native routes, unchanged ------------------------------------------


def test_health_still_answers(server):
    body = server.get("/health").json()
    assert body["ok"] is True
    assert body["models"] == ["zimage-turbo"]
    assert body["device"]["totalMb"] == 16_311
    assert body["torch"]["available"] is True


def test_native_models_route_still_answers(server):
    body = server.get("/models").json()
    entry = body["models"][0]
    assert entry["id"] == "zimage-turbo"
    assert entry["steps"] == 9
    assert entry["vramFloorMb"] == 13_000


def test_native_generate_still_returns_png_base64(server):
    response = server.post("/generate", model="zimage-turbo", prompt="iron", size="1536x864")
    assert response.status_code == 200
    body = response.json()
    # The native shape, which the TypeScript caller in video-generator reads.
    assert base64.b64decode(body["pngBase64"])
    assert "b64_json" not in body
    assert body["steps"] == 9 and body["guidance"] == 0.0
    assert body["seed"] is not None


def test_native_generate_keeps_its_own_400_for_an_illegal_size(server):
    """The native route still refuses rather than snapping.

    `/generate` is a direct request for one size and says so when the model
    cannot do it; only the OpenAI route, whose callers send sizes meant for
    somebody else's model, snaps to the nearest declared one.
    """
    response = server.post("/generate", model="zimage-turbo", prompt="iron", size="1080x1920")
    assert response.status_code == 400
    assert "multiples of 16" in response.json()["error"]
    assert server.painted == []


def test_native_unknown_model_is_still_404(server):
    response = server.post("/generate", model="nope", prompt="iron")
    assert response.status_code == 404


def test_native_load_and_unload_still_work(server):
    assert server.post("/load", model="zimage-turbo").status_code == 200
    assert srv.RESIDENT.model_id == "zimage-turbo"
    body = server.post("/unload").json()
    assert body["unloaded"] == "zimage-turbo"
    assert srv.RESIDENT.model_id is None


def test_v1_models_lists_the_registry(server):
    body = server.get("/v1/models").json()
    assert body["object"] == "list"
    # The registry, then what a picture may name besides (`ALSO_DRAWS`).
    assert [entry["id"] for entry in body["data"]] == [
        "zimage-turbo", "qwen-image-edit-2511"]
    assert body["data"][0]["owned_by"] == "Tongyi-MAI/Z-Image-Turbo"


def test_an_unknown_route_names_the_ones_there_are(server):
    response = server.get("/v1/chat/completions")
    assert response.status_code == 404
    assert "/v1/models" in response.json()["error"]


# --- starting from a picture -----------------------------------------------
#
# The point of these: a reference picture reaches the img2img pipeline with a
# strength, a *fitted* picture reaches it, and a request without one is the
# text-to-image call it always was, byte for byte.


class FakeImagePipe(FakePipe):
    """The img2img pipeline. Records the same way, built from the resident one."""


def draw(server, **body):
    """A native `/generate` call. The route has no default size, so this does."""
    body.setdefault("model", "zimage-turbo")
    body.setdefault("prompt", "a forge")
    body.setdefault("size", "1536x864")
    return server.post("/generate", **body)


class FlakyPipe:
    """Raises a given error for the first `failures` calls, then paints."""

    def __init__(self, error, failures=1):
        self.error = error
        self.failures = failures
        self.calls = 0

    def __call__(self, **kwargs):
        self.calls += 1
        if self.calls <= self.failures:
            raise self.error
        return type("Result", (), {"images": [Image.new("RGB", (8, 8))]})()


def install(monkeypatch, pipe):
    """Make the next load hand out this pipe instead of the harness's."""

    def load(spec, offload):
        srv.RESIDENT.pipe = pipe
        srv.RESIDENT.model_id = spec.id
        return {"resident": spec.id, "seconds": 0.0, "offload": offload}

    monkeypatch.setattr(srv.RESIDENT, "load", load)
    return pipe


# --- a card that is gone is gone -------------------------------------------


UNKNOWN = RuntimeError(
    "CUDA error: unknown error\n"
    "Search for `cudaErrorUnknown' in https://docs.nvidia.com/cuda/ for more "
    "information.\nCUDA kernel errors might be asynchronously reported."
)


def test_a_lost_card_is_reported_once_and_then_refused(server, monkeypatch):
    """用户的原话："it got an errror and persisted on this error"。

    CUDA 上下文掉了之后，这个进程里的每一次调用都会失败，而且每次失败的样
    子都不一样——40 MB 分不出来的"显存不足"（当时还空着 6 GB），然后是
    "unknown error"。所以第一次就说清楚，后面直接拒绝。
    """
    pipe = install(monkeypatch, FlakyPipe(UNKNOWN, failures=99))

    first = draw(server)
    assert first.status_code == 500
    assert "unknown error" in first.json()["error"]

    second = draw(server)
    # 503，不是 500：服务器活着，显卡没了，而且再点一次也是一样的结果。
    assert second.status_code == 503
    assert "restart" in second.json()["error"].lower()
    # 第二次根本没碰显卡。
    assert pipe.calls == 1


def test_health_stops_claiming_to_be_well(server, monkeypatch):
    install(monkeypatch, FlakyPipe(UNKNOWN, failures=99))
    assert server.get("/health").json()["ok"] is True

    draw(server)

    health = server.get("/health").json()
    assert health["ok"] is False
    assert "unknown error" in str(health["lost"])


def test_the_openai_route_refuses_too(server, monkeypatch):
    install(monkeypatch, FlakyPipe(UNKNOWN, failures=99))
    draw(server)

    response = server.image(size="1536x864")
    assert response.status_code == 503
    assert "restart" in response.json()["error"].lower()


def test_running_out_of_memory_is_not_the_end_of_the_world(server, monkeypatch):
    """一张图太大和显卡掉了是两件事。

    为了一次装不下就从此拒绝干活，比它要避免的那个错误更糟。
    """
    pipe = install(
        monkeypatch,
        FlakyPipe(
            RuntimeError(
                "CUDA out of memory. Tried to allocate 2.00 GiB. GPU 0 has a "
                "total capacity of 15.90 GiB of which 1.20 GiB is free."
            ),
            failures=1,
        ),
    )

    assert draw(server).status_code == 500
    # 下一次照常画。
    assert draw(server).status_code == 200
    assert pipe.calls == 2
    assert server.get("/health").json()["ok"] is True


@pytest.mark.parametrize(
    "said",
    [
        "CUDA error: unknown error",
        "CUDA error: unspecified launch failure",
        "RuntimeError: CUDA error: an illegal memory access was encountered",
        "device-side assert triggered",
        # 换错 torch 的那个：卡是 sm_120，装的是 cu124。
        "no kernel image is available for execution on the device",
    ],
)
def test_the_errors_that_mean_the_context_is_gone(said):
    assert srv.lost_the_card(RuntimeError(said)) is not None


@pytest.mark.parametrize(
    "said",
    [
        "CUDA out of memory. Tried to allocate 40.00 MiB",
        "Size must be positive",
        "connection reset by peer",
    ],
)
def test_the_errors_that_do_not(said):
    assert srv.lost_the_card(RuntimeError(said)) is None


# --- the commit charge, which is what actually went wrong ------------------
#
# 用户的原话："we cannot have genserver or other server accumulating the space
# anymore"。当时的样子：working set 0.03 GB，commit charge 61.25 GB，整台机器
# 78.19/79.92 GB 已提交，然后每一次分配——不管多小——都失败，而报出来的话全在
# 讲 CUDA。


def test_it_can_actually_read_the_numbers():
    """量不出来的看门狗等于没有看门狗。

    这一条故意不打桩：如果哪天这两个函数在这台机器上返回 None，那么上面所有
    "超了就拦住"的测试都还会过，而真正的那次事故会再来一遍。
    """
    mine = srv.own_commit_mb()
    assert mine is not None and mine > 0
    room = srv.machine_commit_mb()
    assert room is not None
    used, limit = room
    assert 0 < used <= limit


def test_work_is_refused_only_when_the_last_of_the_commit_is_gone(
    server, monkeypatch
):
    """只剩 200 MB：下一次分配本来就要失败了。"""
    monkeypatch.setattr(
        srv, "machine_commit_mb", lambda: (80 * 1024 - 200, 80 * 1024)
    )
    response = draw(server)
    assert response.status_code == 503
    said = response.json()["error"]
    # 要说清楚剩多少、要多少、以及该做什么。
    assert "commit charge" in said
    assert "79 of 80" in said
    assert server.painted == []


def test_a_machine_that_merely_runs_close_to_its_limit_is_left_alone(
    server, monkeypatch
):
    """这一条就是把每一次重画都挡掉的那个错。

    Windows 的 commit limit 是内存加上一个它自己会调整大小的分页文件：一小时
    里读到过 79.9 GB、66.6 GB、61 GB，而"还剩多少"跟着一起缩，并不代表出了
    问题。这台机器常驻一个 genserver 的时候就稳定在 1 GB 左右，于是第一张之
    后的每一次重画都被"还剩 1.0 GB，需要 4 GB"挡掉了。
    """
    monkeypatch.setattr(srv, "machine_commit_mb", lambda: (60 * 1024, 61 * 1024))
    assert draw(server).status_code == 200


def test_finishing_what_is_already_loaded_needs_less_room(server, monkeypatch):
    """模型已经在显存里的时候，画一张不需要再来 18 GB。

    不然一台内存紧的机器会卡在"装得下但不许画"上。
    """
    draw(server)  # 先把模型装上
    monkeypatch.setattr(srv, "machine_commit_mb", lambda: (74 * 1024, 80 * 1024))
    assert draw(server).status_code == 200


def test_growing_past_the_ceiling_drops_the_model_first(server, monkeypatch):
    """先试着还回去：能还回来就继续干活，冷启动比拒绝服务贵。"""
    dropped = []
    monkeypatch.setattr(srv.RESIDENT, "unload", lambda: dropped.append(True) or 0.0)
    monkeypatch.setattr(srv.RESIDENT, "model_id", "zimage-turbo")
    monkeypatch.setattr(srv, "machine_commit_mb", lambda: (65 * 1024, 66 * 1024))
    readings = iter([60 * 1024, 12 * 1024])
    monkeypatch.setattr(srv, "own_commit_mb", lambda: next(readings))

    srv.watch_own_commit()

    assert dropped == [True]
    assert srv.BLOATED is None


def test_a_leak_it_cannot_give_back_stops_it_taking_work(server, monkeypatch):
    monkeypatch.setattr(srv.RESIDENT, "unload", lambda: 0.0)
    monkeypatch.setattr(srv.RESIDENT, "model_id", "zimage-turbo")
    # 还完之后还是 59 GB，而且机器只剩 6 GB：这就是那次事故。
    monkeypatch.setattr(srv, "own_commit_mb", lambda: 62 * 1024)
    monkeypatch.setattr(srv, "machine_commit_mb", lambda: (65 * 1024, 66 * 1024))

    srv.watch_own_commit()

    assert srv.BLOATED is not None
    assert "62 GB" in srv.BLOATED

    response = draw(server)
    assert response.status_code == 503
    said = response.json()["error"].lower()
    # commit charge 只有进程退出才还得回来，所以只有一个动作有用。
    assert "start it again" in said
    assert server.painted == []


def test_health_says_it_rather_than_waiting_to_be_asked(server, monkeypatch):
    monkeypatch.setattr(srv.RESIDENT, "unload", lambda: 0.0)
    monkeypatch.setattr(srv.RESIDENT, "model_id", "zimage-turbo")
    monkeypatch.setattr(srv, "own_commit_mb", lambda: 62 * 1024)
    monkeypatch.setattr(srv, "machine_commit_mb", lambda: (65 * 1024, 66 * 1024))
    assert server.get("/health").json()["ok"] is True

    srv.watch_own_commit()

    health = server.get("/health").json()
    assert health["ok"] is False
    assert "62 GB" in str(health["bloated"])


def test_being_large_on_a_roomy_machine_is_not_a_reason_to_refuse(
    server, monkeypatch
):
    """这一条就是我上一版犯的错。

    常驻模型 + 建好的 img2img 管线是 23 GB，画完一张"照着照片重画"是 34 GB
    ——涨的那 11 GB 是 CPU offload 第一次用到 transformer 时在主机上摆出来的
    那份，本来就是这么设计的，也不会还回来。上一版的上限是 28 GB，于是第一
    张真正画成功的图刚画完，下一次请求就被自己拦掉了。

    伤害在机器没内存，不在这个进程大。
    """
    dropped = []
    monkeypatch.setattr(srv.RESIDENT, "unload", lambda: dropped.append(True) or 0.0)
    monkeypatch.setattr(srv, "own_commit_mb", lambda: 60 * 1024)
    # 机器还剩 60 GB。
    monkeypatch.setattr(srv, "machine_commit_mb", lambda: (20 * 1024, 80 * 1024))

    srv.watch_own_commit()

    assert srv.BLOATED is None
    assert dropped == []
    # 但要说一声，万一它还在涨。
    assert "60 GB" in str(srv.NOTED)
    assert draw(server).status_code == 200


def test_what_one_redraw_costs_is_in_the_log(server, capfd):
    """每一张都记一行，而不是等出事了再去倒推。"""
    draw(server)
    # readouterr() 只读一次，两条流要一起拿。
    captured = capfd.readouterr()
    said = captured.out + captured.err
    assert "peak VRAM" in said
    assert "commit charge" in said


def test_an_ordinary_size_is_left_alone(server, monkeypatch):
    dropped = []
    monkeypatch.setattr(srv.RESIDENT, "unload", lambda: dropped.append(True) or 0.0)
    monkeypatch.setattr(srv.RESIDENT, "model_id", "zimage-turbo")
    monkeypatch.setattr(srv, "own_commit_mb", lambda: 14 * 1024)

    srv.watch_own_commit()

    assert dropped == []
    assert srv.BLOATED is None


def test_a_generation_in_flight_is_not_interrupted(server, monkeypatch):
    """看门狗不能把正在画的那一张掐掉——下一轮再看就是了。"""
    dropped = []
    monkeypatch.setattr(srv.RESIDENT, "unload", lambda: dropped.append(True) or 0.0)
    monkeypatch.setattr(srv.RESIDENT, "model_id", "zimage-turbo")
    monkeypatch.setattr(srv, "own_commit_mb", lambda: 62 * 1024)
    monkeypatch.setattr(srv, "BUSY_WAIT_SECONDS", 0.05)

    srv.RESIDENT.lock.acquire()
    try:
        srv.watch_own_commit()
    finally:
        srv.RESIDENT.lock.release()

    assert dropped == []
    assert srv.BLOATED is None


def test_the_commit_charge_is_in_every_answer(server):
    """涨没涨，看一眼日志就知道，不用再花一个下午。"""
    body = draw(server).json()
    assert body["commitMb"] == 2 * 1024
    report = server.get("/health").json()["commit"]
    assert report["ownMb"] == 2 * 1024
    assert report["ceilingMb"] == srv.MAX_OWN_COMMIT_MB
    assert report["machineLimitMb"] == 80 * 1024


def test_a_failed_generation_hands_back_what_it_can(server, monkeypatch):
    """失败的那一次正是分配器攥着一堆没人要再读的块的时候。"""
    install(monkeypatch, FlakyPipe(RuntimeError("something went wrong"), failures=1))
    emptied_before = srv.torch.cuda.emptied

    assert draw(server).status_code == 500

    assert srv.torch.cuda.emptied > emptied_before


def test_giving_back_never_raises_even_when_nothing_works(monkeypatch):
    """显卡刚掉的时候，下面每一个调用都会抛。"""

    class Angry:
        def empty_cache(self):
            raise RuntimeError("CUDA error: unknown error")

        def ipc_collect(self):
            raise RuntimeError("CUDA error: unknown error")

    monkeypatch.setattr(srv, "torch", type("T", (), {"cuda": Angry()})())
    srv.give_back_what_we_can()  # 不抛就是通过


def test_something_watches_even_with_the_idle_unload_switched_off(monkeypatch):
    """GEN_IDLE_SECONDS 默认是 0，所以在这之前根本没有后台线程。

    没有线程就没人看着它长大——那次 61 GB 就是这么来的。
    """
    monkeypatch.setattr(srv, "IDLE_SECONDS", 0.0)
    monkeypatch.setattr(srv, "IDLE_CHECK_SECONDS", 3600.0)
    monkeypatch.setattr(srv, "IDLE_THREAD", None)
    try:
        srv.start_idle_worker()
        assert srv.IDLE_THREAD is not None
        assert srv.IDLE_THREAD.is_alive()
    finally:
        srv.stop_idle_worker()


def a_png(width=40, height=10, colour=(200, 40, 40)):
    """Base64 of a real PNG, which is what a caller sends."""
    buffer = io.BytesIO()
    Image.new("RGB", (width, height), colour).save(buffer, format="PNG")
    return base64.b64encode(buffer.getvalue()).decode("ascii")


@pytest.fixture
def redraw(server, monkeypatch):
    """`server`, with an img2img pipeline that needs no diffusers and no card."""
    image_pipe = FakeImagePipe()
    monkeypatch.setattr(srv.RESIDENT, "starting_from_image", lambda spec: image_pipe)
    server.image_pipe = image_pipe
    return server


def test_the_picture_and_the_strength_reach_the_img2img_pipeline(redraw):
    response = draw(redraw, image=a_png(), strength=0.5)
    assert response.status_code == 200, response.text
    assert redraw.pipe.calls == [], "the text-to-image pipeline must not be used"
    call = redraw.image_pipe.calls[0]
    assert call["strength"] == 0.5
    assert call["image"].size == (1536, 864)


def test_the_picture_is_fitted_to_the_size_that_was_asked_for(redraw):
    """A 4:1 photo into a 9:16 frame: cover-crop, never squashed or letterboxed."""
    body = draw(
        redraw, size="864x1536", image=a_png(width=400, height=100)
    ).json()
    assert (body["width"], body["height"]) == (864, 1536)
    assert redraw.image_pipe.calls[0]["image"].size == (864, 1536)


def test_the_default_strength_redraws_but_keeps_the_composition(redraw):
    body = draw(redraw, image=a_png()).json()
    assert body["strength"] == srv.DEFAULT_STRENGTH == 0.75
    assert body["fromImage"] is True


def test_the_step_count_is_scaled_so_the_model_still_gets_its_nine(redraw):
    """img2img runs about ``steps * strength`` of them; 9 is what it needs."""
    body = draw(redraw, image=a_png(), strength=0.75).json()
    assert body["steps"] == 12
    assert redraw.image_pipe.calls[0]["num_inference_steps"] == 12


def test_a_tiny_strength_does_not_ask_for_ninety_steps(redraw):
    body = draw(redraw, image=a_png(), strength=0.05).json()
    assert body["steps"] == 18


def test_an_explicit_step_count_is_left_alone(redraw):
    body = draw(redraw, image=a_png(), steps=4).json()
    assert body["steps"] == 4


@pytest.mark.parametrize("strength", [0, 0.0, -0.5, 1.5, 2])
def test_an_impossible_strength_is_refused(redraw, strength):
    response = draw(redraw, image=a_png(), strength=strength)
    assert response.status_code == 400
    assert "strength" in response.json()["error"]


@pytest.mark.parametrize("value", ["", "   ", "not base64!!", 7, None])
def test_something_that_is_not_a_picture_is_refused(redraw, value):
    response = draw(redraw, image=value)
    if value is None:
        # No picture at all is the plain text-to-image call, not an error.
        assert response.status_code == 200
        assert response.json()["fromImage"] is False
        return
    assert response.status_code == 400
    assert "image" in response.json()["error"]


def test_a_base64_blob_that_is_not_an_image_is_refused(redraw):
    blob = base64.b64encode(b"\x00\x01\x02 this is not a picture").decode("ascii")
    response = draw(redraw, image=blob)
    assert response.status_code == 400
    assert "picture" in response.json()["error"]


def test_a_picture_over_the_limit_is_refused(redraw, monkeypatch):
    monkeypatch.setattr(srv, "MAX_REFERENCE_MB", 1)
    import os

    noise = Image.frombytes("RGB", (900, 900), os.urandom(900 * 900 * 3))
    buffer = io.BytesIO()
    noise.save(buffer, format="PNG")
    assert buffer.tell() > srv.MB, "the fixture must exceed the limit it tests"
    response = draw(
        redraw, image=base64.b64encode(buffer.getvalue()).decode("ascii")
    )
    assert response.status_code == 400
    assert "MB" in response.json()["error"]


def test_a_data_url_is_accepted(redraw):
    response = draw(redraw, image="data:image/png;base64," + a_png())
    assert response.status_code == 200


def test_the_openai_route_carries_the_picture_through(redraw):
    response = redraw.image(image=a_png(), strength=0.4, size="864x1536")
    assert response.status_code == 200, response.text
    assert response.json()["data"][0]["b64_json"]
    call = redraw.image_pipe.calls[0]
    assert call["strength"] == 0.4
    assert call["image"].size == (864, 1536)


def test_text_to_image_is_untouched_when_no_picture_is_sent(redraw):
    body = draw(redraw).json()
    assert redraw.image_pipe.calls == []
    call = redraw.pipe.calls[0]
    assert "image" not in call and "strength" not in call
    assert body["steps"] == 9
    assert body["fromImage"] is False
    assert body["strength"] is None


def test_an_entry_that_cannot_do_it_says_so(redraw, monkeypatch):
    import dataclasses

    spec = dataclasses.replace(srv.REGISTRY["zimage-turbo"], img2img="")
    monkeypatch.setitem(srv.REGISTRY, "zimage-turbo", spec)
    native = draw(redraw, image=a_png())
    assert native.status_code == 400
    assert "img2img" in native.json()["error"]
    openai = redraw.image(image=a_png())
    assert openai.status_code == 422


def test_the_registry_advertises_the_capability(server):
    entry = server.get("/models").json()["models"][0]
    assert entry["img2img"] == "ZImageImg2ImgPipeline"


# --- the second pipeline over the same weights -----------------------------


class FakeDiffusers:
    """Stands in for the `diffusers` module `starting_from_image` imports."""

    __version__ = "0.37.0+stand-in"

    def __init__(self, with_class=True):
        self.built_from = []
        self.built_with = []
        if with_class:
            outer = self

            class ZImageImg2ImgPipeline:
                @staticmethod
                def from_pipe(pipe, **kwargs):
                    outer.built_from.append(pipe)
                    outer.built_with.append(kwargs)
                    return FakeImagePipe()

            self.ZImageImg2ImgPipeline = ZImageImg2ImgPipeline


@pytest.fixture
def resident(monkeypatch):
    """A resident text-to-image pipeline, with `diffusers` stood in for."""
    fake = FakeDiffusers()
    monkeypatch.setitem(sys.modules, "diffusers", fake)
    monkeypatch.setattr(srv.RESIDENT, "pipe", FakePipe())
    monkeypatch.setattr(srv.RESIDENT, "model_id", "zimage-turbo")
    monkeypatch.setattr(srv.RESIDENT, "image_pipe", None)
    return fake


def test_it_is_built_from_the_resident_pipeline_not_loaded_again(resident):
    """A second load would ask a 16 GB card for a second 12 GB transformer."""
    spec = srv.REGISTRY["zimage-turbo"]
    built = srv.RESIDENT.starting_from_image(spec)
    assert resident.built_from == [srv.RESIDENT.pipe]
    assert isinstance(built, FakeImagePipe)


def test_what_building_it_costs_is_measured(resident, monkeypatch):
    """这一步的代价以前没人量过。

    一台刚起来的服务器画第一张"照着照片重画"就到了 52 GB commit charge，而
    中间唯一没被量过的就是这一行：``from_pipe`` 共用权重，但钩子、pinned 的
    主机缓冲、accelerate 可能重新摆出来的东西都不是白来的，而 pinned 内存是
    还不回去、也换不出去的 commit charge。
    """
    monkeypatch.setattr(srv, "torch", FakeTorch())
    readings = iter([10 * 1024, 11 * 1024])
    monkeypatch.setattr(srv, "own_commit_mb", lambda: next(readings))

    srv.RESIDENT.starting_from_image(srv.REGISTRY["zimage-turbo"])

    assert srv.RESIDENT.image_pipe_grew_mb == 1024
    assert srv.RESIDENT.image_pipe is not None


def test_a_build_that_eats_the_machine_is_stopped_on_the_spot(resident, monkeypatch):
    """超了就当场放手，而不是留着一个不准用的管线等下一次请求被拒。"""
    monkeypatch.setattr(srv, "torch", FakeTorch())
    readings = iter([10 * 1024, 60 * 1024, 59 * 1024])
    monkeypatch.setattr(srv, "own_commit_mb", lambda: next(readings))

    with pytest.raises(srv.Leaking) as caught:
        srv.RESIDENT.starting_from_image(srv.REGISTRY["zimage-turbo"])

    said = str(caught.value)
    # 两头的数都要在：看到的人要知道是这一步涨上去的。
    assert "10 GB" in said and "60 GB" in said
    assert "was not drawn" in said
    assert srv.RESIDENT.image_pipe is None


def test_it_is_built_in_the_dtype_it_was_loaded_with(resident, monkeypatch):
    """不说 dtype 的话，diffusers 会把整个模型铸成 float32。

    ``from_pipe`` 最后一行是 ``new_pipeline.to(dtype=dtype)``，而不传的时候
    那个 dtype 是 ``torch.float32``。于是一个 bfloat16 的 transformer 会按
    两倍大小重建一遍，每个参数都是新张量，而原来那份还被常驻管线引用着。
    量到的数字是一次重画 +29786 MB commit charge，接着整台机器 79/79 GB 已
    提交，然后以"40 MB 分不出来的显存不足（还空着 5.76 GB）"的样子冒出来。
    """
    monkeypatch.setattr(srv, "torch", FakeTorch())
    srv.RESIDENT.starting_from_image(srv.REGISTRY["zimage-turbo"])
    assert resident.built_with == [{"torch_dtype": FakeTorch.bfloat16}]


def test_it_is_built_once_and_then_reused(resident):
    spec = srv.REGISTRY["zimage-turbo"]
    first = srv.RESIDENT.starting_from_image(spec)
    assert srv.RESIDENT.starting_from_image(spec) is first
    assert len(resident.built_from) == 1


def test_unloading_lets_go_of_it_too(resident, monkeypatch):
    """It holds the same transformer; left behind, the card stays full."""
    monkeypatch.setattr(srv, "torch", FakeTorch())
    srv.RESIDENT.starting_from_image(srv.REGISTRY["zimage-turbo"])
    assert srv.RESIDENT.image_pipe is not None
    srv.RESIDENT.unload()
    assert srv.RESIDENT.image_pipe is None


def test_it_refuses_when_nothing_is_resident(resident, monkeypatch):
    monkeypatch.setattr(srv.RESIDENT, "model_id", None)
    monkeypatch.setattr(srv.RESIDENT, "pipe", None)
    with pytest.raises(RuntimeError, match="not resident"):
        srv.RESIDENT.starting_from_image(srv.REGISTRY["zimage-turbo"])


def test_it_names_the_class_when_diffusers_is_too_old(monkeypatch):
    monkeypatch.setitem(sys.modules, "diffusers", FakeDiffusers(with_class=False))
    monkeypatch.setattr(srv.RESIDENT, "pipe", FakePipe())
    monkeypatch.setattr(srv.RESIDENT, "model_id", "zimage-turbo")
    monkeypatch.setattr(srv.RESIDENT, "image_pipe", None)
    with pytest.raises(RuntimeError, match="ZImageImg2ImgPipeline"):
        srv.RESIDENT.starting_from_image(srv.REGISTRY["zimage-turbo"])


def test_an_entry_without_one_says_so(resident):
    import dataclasses

    spec = dataclasses.replace(srv.REGISTRY["zimage-turbo"], img2img="")
    with pytest.raises(ValueError, match="img2img"):
        srv.RESIDENT.starting_from_image(spec)


# --- drawing a new picture with reference pictures ---------------------------
#
# The same person, place or thing in every scene: the references are shown to
# another model (Qwen-Image-Edit) beside an empty canvas. What matters is that
# they reach that model, as pictures, in order, and that nothing else does.

DRAWER = srv.WITH_REFERENCES["zimage-turbo"].id


def test_the_references_reach_the_drawing_model_in_order(server):
    first, second = a_png(colour=(255, 0, 0)), a_png(colour=(0, 0, 255))
    response = draw(server, references=[first, second], prompt="the two of them")
    assert response.status_code == 200, response.text
    call = server.pipe.calls[0]
    assert [picture.getpixel((0, 0)) for picture in call["image"]] == [
        (255, 0, 0), (0, 0, 255)]
    assert call["prompt"] == "the two of them"
    body = response.json()
    assert body["references"] == 2
    assert body["drawnBy"] == DRAWER
    assert server.loads == [(DRAWER, True)]


def test_it_runs_distilled_without_guidance(server):
    body = draw(server, references=[a_png()]).json()
    call = server.pipe.calls[0]
    assert "guidance_scale" not in call, "the model ignores it and warns"
    assert call["true_cfg_scale"] == 1.0
    assert call["num_inference_steps"] == body["steps"] == 4
    assert "negative_prompt" not in call


def test_the_size_asked_for_is_the_size_drawn(server):
    draw(server, references=[a_png(width=40, height=80)], size="864x1536")
    call = server.pipe.calls[0]
    assert (call["width"], call["height"]) == (864, 1536)


def test_a_huge_reference_is_made_smaller_and_a_small_one_left_alone(server):
    draw(server, references=[a_png(width=4000, height=1000), a_png(width=64, height=32)])
    big, small = server.pipe.calls[0]["image"]
    assert big.size == (srv.REFERENCE_LONG_EDGE, 512)
    assert small.size == (64, 32)


def test_more_references_than_the_model_takes_are_refused(server):
    most = srv.ASSEMBLIES[DRAWER].most_references
    response = draw(server, references=[a_png()] * (most + 1))
    assert response.status_code == 400
    assert f"at most {most}" in response.json()["error"]
    assert server.pipe.calls == []


@pytest.mark.parametrize("value", [[], "a picture", {"a": 1}])
def test_references_that_are_not_a_list_of_pictures_are_refused(server, value):
    response = draw(server, references=value)
    assert response.status_code == 400
    assert "references" in response.json()["error"]


def test_something_in_the_list_that_is_not_a_picture_is_refused(server):
    response = draw(server, references=[a_png(), "not base64!!"])
    assert response.status_code == 400
    assert "image" in response.json()["error"]
    assert server.pipe.calls == []


def test_a_picture_to_redraw_and_references_together_are_refused(server):
    response = draw(server, image=a_png(), references=[a_png()])
    assert response.status_code == 400
    assert "not both" in response.json()["error"]


def test_a_negative_prompt_is_refused_rather_than_ignored(server):
    response = draw(server, references=[a_png()], negativePrompt="blurry")
    assert response.status_code == 400
    assert "negative" in response.json()["error"]


def test_the_openai_route_carries_the_references_and_says_how_many(server):
    response = server.image(references=[a_png(), a_png()], size="1536x1024")
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["data"][0]["b64_json"]
    assert body["references"] == 2
    assert len(server.pipe.calls[0]["image"]) == 2
    assert server.loads == [(DRAWER, True)]


def test_a_plain_picture_on_the_openai_route_says_none(server):
    body = server.image().json()
    assert body["references"] == 0


def test_an_entry_with_no_model_for_references_says_so(server, monkeypatch):
    monkeypatch.setattr(srv, "WITH_REFERENCES", {})
    assert draw(server, references=[a_png()]).status_code == 400
    openai = server.image(references=[a_png()])
    assert openai.status_code == 422
    assert "reference" in openai.json()["error"]["message"]


def test_the_next_plain_picture_puts_the_plain_model_back(server):
    draw(server, references=[a_png()])
    draw(server)
    assert [model for model, _ in server.loads] == [DRAWER, "zimage-turbo"]


def test_health_says_which_model_draws_with_references(server):
    body = server.get("/health").json()
    assert body["withReferences"] == {"zimage-turbo": DRAWER, DRAWER: DRAWER}
    assert body["alsoDraws"] == [DRAWER]


# --- Qwen-Image-Edit named for a picture itself: one model, one style --------
#
# It only ever draws from pictures. Named as the model, it draws a prompt
# alone on a blank canvas, a photograph shown as Picture 1, and references as
# they are, so a whole video is drawn by it and the card never swaps models.


def qwen(server, **body):
    body.setdefault("model", DRAWER)
    body.setdefault("prompt", "a clock shop at night")
    body.setdefault("size", "1536x864")
    return server.post("/generate", **body)


def test_a_prompt_alone_is_painted_on_a_blank_canvas(server):
    body = qwen(server).json()
    call = server.pipe.calls[0]
    [canvas] = call["image"]
    assert canvas.size == (1536, 864)
    assert canvas.getpixel((0, 0)) == srv.CANVAS_GREY
    assert call["prompt"] == ("Picture 1 is only a blank canvas: keep nothing from it. "
                              "Paint over all of it this new picture: a clock shop at night.")
    assert call["true_cfg_scale"] == 1.0 and call["num_inference_steps"] == 4
    assert (body["canvas"], body["references"], body["drawnBy"]) == (True, 0, DRAWER)
    assert server.loads == [(DRAWER, True)]


def test_the_openai_route_takes_it_by_name(server):
    response = server.image(model=DRAWER, size="1024x1536")
    assert response.status_code == 200, response.text
    assert server.pipe.calls[0]["image"][0].size == (864, 1536)
    assert response.json()["references"] == 0


def test_references_are_drawn_with_as_they_are(server):
    body = qwen(server, references=[a_png(), a_png()]).json()
    call = server.pipe.calls[0]
    assert len(call["image"]) == 2
    assert call["prompt"] == "a clock shop at night"
    assert (body["canvas"], body["references"]) == (False, 2)


def test_a_whole_video_is_drawn_without_swapping_models(server):
    qwen(server)
    qwen(server, references=[a_png()])
    qwen(server, image=a_png(), follow="picture")
    assert server.loads == [(DRAWER, True)]


@pytest.mark.parametrize("asked, said", [
    ({"follow": "picture", "prompt": "Redraw this exact image in this style: ink."},
     "Redraw this exact image in this style: ink."),
    ({"follow": "outlines"},
     "Redraw Picture 1 as a new picture, keeping its composition and the shape and "
     "position of everything in it: a clock shop at night."),
    ({"strength": 0.55},
     "Redraw Picture 1 as this picture, keeping its subject, composition and "
     "framing: a clock shop at night."),
    ({},
     "Draw this picture, using Picture 1 only as a loose guide to its subject and "
     "composition: a clock shop at night."),
    ({"strength": 0.95},
     "Draw this picture, using Picture 1 only as a loose guide to its subject and "
     "composition: a clock shop at night."),
])
def test_a_photograph_is_shown_as_picture_one_with_what_to_do(server, asked, said):
    photo = a_png(colour=(1, 2, 3))
    body = qwen(server, image=photo, **asked).json()
    call = server.pipe.calls[0]
    assert [picture.getpixel((0, 0)) for picture in call["image"]] == [(1, 2, 3)]
    assert call["prompt"] == said
    assert "strength" not in call and "control_image" not in call
    assert (body["fromImage"], body["canvas"], body["references"]) == (True, False, 0)


def test_the_openai_route_lets_it_redraw_a_photograph(server):
    response = server.image(model=DRAWER, image=a_png(), follow="outlines")
    assert response.status_code == 200, response.text
    assert server.pipe.calls[0]["prompt"].startswith("Redraw Picture 1")


def test_a_way_to_follow_it_does_not_know_is_refused(server):
    response = qwen(server, image=a_png(), follow="sideways")
    assert response.status_code == 400
    assert "follow" in response.json()["error"]


def test_a_negative_prompt_is_refused_on_the_canvas_too(server):
    response = qwen(server, negativePrompt="blurry")
    assert response.status_code == 400
    assert "negative" in response.json()["error"]


def test_zimage_is_untouched_by_it(server):
    body = draw(server).json()
    call = server.pipe.calls[0]
    assert "image" not in call and "true_cfg_scale" not in call
    assert (body["canvas"], body["drawnBy"]) == (False, "zimage-turbo")


def test_get_models_is_unchanged_by_it(server):
    """Its other reader compares the list field by field."""
    ids = [entry["id"] for entry in server.get("/models").json()["models"]]
    assert ids == ["zimage-turbo"]


def test_the_assembly_names_what_it_is_missing_before_reading_anything(monkeypatch):
    import types

    fake = types.ModuleType("diffusers")
    fake.__version__ = "0.41.0+stand-in"
    for name in ("QwenImageEditPlusPipeline", "QwenImageTransformer2DModel",
                 "GGUFQuantizationConfig", "FlowMatchEulerDiscreteScheduler"):
        setattr(fake, name, object)
    transformers = types.ModuleType("transformers")
    transformers.__version__ = "5.0.0"
    transformers.Qwen2_5_VLForConditionalGeneration = object
    monkeypatch.setitem(sys.modules, "diffusers", fake)
    monkeypatch.setitem(sys.modules, "transformers", transformers)
    import importlib.util as util

    real = util.find_spec
    there = {"gguf": None, "peft": object(), "torchvision": object(), "bitsandbytes": None}
    monkeypatch.setattr(
        util, "find_spec",
        lambda name, *a, **k: there[name] if name in there else real(name, *a, **k),
    )
    spec = srv.WITH_REFERENCES["zimage-turbo"]
    with pytest.raises(RuntimeError, match="gguf, bitsandbytes") as raised:
        srv.assemble(spec, srv.ASSEMBLIES[spec.id])
    assert "requirements-references.txt" in str(raised.value)


# --- the commit charge is kept while the weights are on the card -------------
#
# Every picture used to end by asking Windows for 12 GB it had just trimmed
# away, and the third one of a fresh server died inside `module.to("cpu")`.

windows_only = pytest.mark.skipif(
    sys.platform != "win32", reason="commit charge is a Windows quantity"
)


class FakeTensor:
    def __init__(self, module, megabytes):
        self._module = module
        self._bytes = megabytes * MB

    @property
    def device(self):
        return type("Device", (), {"type": self._module.where})()

    def numel(self):
        return self._bytes

    def element_size(self):
        return 1


class FakeModule:
    def __init__(self, megabytes=200):
        self.where = "cpu"
        self._tensor = FakeTensor(self, megabytes)

    def parameters(self):
        return iter([self._tensor])

    def buffers(self):
        return iter([])


@pytest.fixture
def offload_hook(monkeypatch):
    """accelerate's hook, reduced to the two moves it makes."""
    import types

    class CpuOffload:
        def init_hook(self, module):
            # What the real one must find: the charge already given up.
            module.held_when_it_came_back = srv.HELD.held_mb()
            module.where = "cpu"
            return module

        def pre_forward(self, module, *args, **kwargs):
            module.where = "cuda"
            return args, kwargs

    hooks = types.ModuleType("accelerate.hooks")
    hooks.CpuOffload = CpuOffload
    package = types.ModuleType("accelerate")
    package.hooks = hooks
    monkeypatch.setitem(sys.modules, "accelerate", package)
    monkeypatch.setitem(sys.modules, "accelerate.hooks", hooks)
    monkeypatch.setattr(srv, "HOLD_COMMIT", True)
    assert srv.hold_commit_through_offload() is True
    yield CpuOffload()
    srv.HELD.release_all()


@windows_only
def test_holding_is_real_commit_charge_and_comes_back():
    before = srv.own_commit_mb()
    assert srv.HELD.hold(1, 256 * MB) == 256 * MB
    try:
        assert srv.own_commit_mb() - before >= 250
        assert srv.HELD.held_mb() == 256
    finally:
        srv.HELD.release(1)
    assert srv.own_commit_mb() - before < 50
    assert srv.HELD.held_mb() == 0


@windows_only
def test_weights_that_go_to_the_card_leave_their_charge_behind(offload_hook):
    transformer = FakeModule(megabytes=200)
    offload_hook.pre_forward(transformer)
    assert transformer.where == "cuda"
    assert srv.HELD.held_mb() == 280


@windows_only
def test_it_is_given_up_just_before_they_come_back(offload_hook):
    transformer = FakeModule(megabytes=200)
    offload_hook.pre_forward(transformer)
    offload_hook.init_hook(transformer)
    assert transformer.held_when_it_came_back == 0
    assert srv.HELD.held_mb() == 0


@windows_only
def test_a_module_already_on_the_card_is_not_charged_twice(offload_hook):
    transformer = FakeModule(megabytes=200)
    offload_hook.pre_forward(transformer)
    offload_hook.pre_forward(transformer)
    assert srv.HELD.held_mb() == 280


@windows_only
def test_something_as_small_as_the_vae_is_not_worth_holding(offload_hook):
    vae = FakeModule(megabytes=8)
    offload_hook.pre_forward(vae)
    assert srv.HELD.held_mb() == 0


@windows_only
def test_unloading_gives_all_of_it_back(offload_hook, monkeypatch):
    monkeypatch.setattr(srv, "torch", None)
    offload_hook.pre_forward(FakeModule(megabytes=200))
    srv.RESIDENT.unload()
    assert srv.HELD.held_mb() == 0


@windows_only
def test_it_can_be_switched_off(monkeypatch):
    monkeypatch.setattr(srv, "HOLD_COMMIT", False)
    assert srv.HELD.hold(2, 256 * MB) == 0
    assert srv.hold_commit_through_offload() is False
