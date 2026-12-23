import hashlib
import http.server
import json
import threading

import pytest

from backend import model_manager as mm
from backend.auth import RateLimiter
from backend.config import RuntimeConfig, Settings
from backend.inference import ReasoningSplitter, StopFilter, _merge_system

from .conftest import ADMIN_KEY


@pytest.mark.parametrize("size", [1, 2, 3, 7, 100])
@pytest.mark.parametrize("text, opened, expected", [
    ("why\n</think>\n\nanswer", True, ("why\n", "answer")),
    ("<think>why</think>answer", False, ("why", "answer")),
    ("\n<think>\n\n</think>\n\nanswer", False, ("\n\n", "answer")),
    ("plain <b>answer</b>", False, ("", "plain <b>answer</b>")),
    ("<thin ice", False, ("", "<thin ice")),
    ("cut off </thi", True, ("cut off </thi", "")),
    ("a</think>b</think>c", True, ("a", "b</think>c")),
])
def test_reasoning_splitter(text, opened, expected, size):
    splitter, out = ReasoningSplitter(opened), {"reasoning": "", "content": ""}
    for i in range(0, len(text), size):
        for kind, chunk in splitter.feed(text[i:i + size]):
            out[kind] += chunk
    for kind, chunk in splitter.feed("", final=True):
        out[kind] += chunk
    assert (out["reasoning"], out["content"]) == expected


@pytest.mark.parametrize("size", [1, 2, 5])
def test_stop_filter(size):
    stopper, text = StopFilter(["END", "\n\n"]), "abcENxEND!!"
    out = "".join(stopper.feed(text[i:i + size]) for i in range(0, len(text), size))
    assert out == "abcENx" and stopper.hit


def test_stop_filter_releases_a_partial_match():
    stopper = StopFilter(["END"])
    assert stopper.feed("abEN") + stopper.feed("", final=True) == "abEN" and not stopper.hit


def test_merge_system():
    user = {"role": "user", "content": "q"}
    assert _merge_system([user], "") == [user]
    assert _merge_system([user], "default")[0]["content"] == "default"
    many = [{"role": "system", "content": "a"}, user, {"role": "system", "content": "b"}]
    assert _merge_system(many, "default") == [{"role": "system", "content": "a\n\nb"}, user]


def test_rate_limiter_window(monkeypatch):
    now = [100.0]
    monkeypatch.setattr("backend.auth.time.monotonic", lambda: now[0])
    limiter = RateLimiter()
    assert [limiter.check("k", 2) for _ in range(2)] == [None, None]
    assert limiter.check("k", 2) and limiter.check("other", 2) is None
    now[0] += 61
    assert limiter.check("k", 2) is None


def test_builtin_r1_template():
    source = (mm.TEMPLATE_DIR / "deepseek-r1.jinja").read_text(encoding="utf-8")
    template = mm.ChatTemplate(source, "<B>", "<E>")
    messages = [{"role": "system", "content": "S"}, {"role": "user", "content": "q"},
                {"role": "assistant", "content": "<think>x</think>a"}, {"role": "user", "content": "r"}]
    head = "<B>S<｜User｜>q<｜Assistant｜>a<E><｜User｜>r<｜Assistant｜>"
    assert template.render(messages, True) == head + "<think>\n"
    assert template.render(messages, False) == head + "<think>\n\n</think>\n\n"


def test_template_from_a_model_file_is_sandboxed():
    template = mm.ChatTemplate("{{ messages.__class__.__mro__[1].__subclasses__() }}", "", "")
    with pytest.raises(Exception, match="unsafe"):
        template.render([], True)


def test_registry_is_pinned_and_honest():
    models = {m["id"]: m for m in json.loads(mm.REGISTRY_PATH.read_text(encoding="utf-8"))["models"]}
    for m in models.values():
        assert len(m["sha256"]) == 64 and len(m["revision"]) == 40
        assert m["file"].endswith("Q4_K_M.gguf") and m["license"] and m["uncensored_evidence"]
    assert models["deepseek-r1-llama-8b-abliterated"]["uncensored"] is None


# --- memory limits ------------------------------------------------------------------------------


def test_too_little_memory_is_refused_and_keeps_the_old_model(models_dir, tmp_path, monkeypatch):
    settings = Settings(admin_api_key=ADMIN_KEY, models_dir=models_dir, data_dir=tmp_path, _env_file=None)
    manager = mm.ModelManager(settings)
    cfg = RuntimeConfig(active_model="test-fixture", n_ctx=1024)
    manager.load(cfg)
    monkeypatch.setattr(mm, "memory_info", lambda: {"total": 10**9, "available": 0})
    with pytest.raises(mm.ModelError, match="Not enough memory"):
        manager.load(cfg.model_copy(update={"n_ctx": 32768}))
    assert manager.state == "ready" and manager.loaded and manager.loaded.n_ctx == 1024
    manager.unload()


def test_kv_cache_estimate_for_r1_1_5b():
    meta = {"general.architecture": "qwen2", "qwen2.block_count": "28",
            "qwen2.embedding_length": "1536", "qwen2.attention.head_count": "12",
            "qwen2.attention.head_count_kv": "2"}
    assert mm.kv_cache_bytes(meta, 4096) == 2 * 28 * 4096 * 256 * 2  # 117 MB


# --- downloads -----------------------------------------------------------------------------------


PAYLOAD = bytes(range(256)) * 8192


@pytest.fixture
def hub():
    """A stand-in for huggingface.co that drops the first connection half way."""
    seen: list[str | None] = []

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            wanted = self.headers.get("Range")
            seen.append(wanted)
            start = int(wanted[6:-1]) if wanted else 0
            self.send_response(206 if wanted else 200)
            self.send_header("Content-Length", str(len(PAYLOAD) - start))
            self.end_headers()
            self.wfile.write(PAYLOAD[start:] if len(seen) > 1 else PAYLOAD[: len(PAYLOAD) // 2])

        def log_message(self, *_):
            pass

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_port}", seen
    server.shutdown()
    server.server_close()


def entry(folder, digest: str) -> mm.ModelEntry:
    info = {"repo": "a/b", "revision": "c", "file": "m.gguf", "size": len(PAYLOAD), "sha256": digest}
    return mm.ModelEntry("m", folder / "m.gguf", info, True)


def test_download_resumes_and_verifies(tmp_path, hub):
    url, seen = hub
    path = mm.download(entry(tmp_path, hashlib.sha256(PAYLOAD).hexdigest()), base_url=url)
    assert path.read_bytes() == PAYLOAD
    assert seen[0] is None and seen[1].startswith("bytes=")


def test_corrupt_download_is_deleted(tmp_path, hub):
    with pytest.raises(mm.ModelError, match="SHA-256"):
        mm.download(entry(tmp_path, "0" * 64), base_url=hub[0])
    assert list(tmp_path.iterdir()) == []
