"""Finding, verifying, downloading, sizing and loading GGUF models."""

from __future__ import annotations

import hashlib
import json
import logging
import re
import shutil
import threading
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx
import psutil
from jinja2.ext import loopcontrols
from jinja2.sandbox import ImmutableSandboxedEnvironment

from .config import RuntimeConfig, Settings, cpu_quota
from .errors import APIError

log = logging.getLogger("deepseek.models")

REGISTRY_PATH = Path(__file__).with_name("models.json")
TEMPLATE_DIR = Path(__file__).with_name("templates")
SHARD = re.compile(r"-(\d{5})-of-(\d{5})\.gguf$")


class ModelError(Exception):
    """A model could not be downloaded or loaded. The message is safe to show an admin."""


# --- memory -------------------------------------------------------------------------------


def memory_info() -> dict[str, int]:
    """Total and available RAM, respecting a container's cgroup v2 limit if there is one."""
    vm = psutil.virtual_memory()
    total, available = vm.total, vm.available
    try:
        limit = Path("/sys/fs/cgroup/memory.max").read_text().strip()
        if limit != "max" and int(limit) < total:
            total = int(limit)
            used = int(Path("/sys/fs/cgroup/memory.current").read_text())
            stat = Path("/sys/fs/cgroup/memory.stat").read_text()
            if match := re.search(r"^inactive_file (\d+)$", stat, re.M):
                used -= int(match.group(1))  # page cache the kernel can drop
            available = min(available, max(0, total - used))
    except (OSError, ValueError):
        pass
    return {"total": total, "available": available}


def kv_cache_bytes(meta: dict[str, str], n_ctx: int) -> int:
    """Upper-bound size of an f16 KV cache, computed from GGUF metadata."""
    arch = meta.get("general.architecture", "")

    def num(key: str, default: int = 0) -> int:
        try:
            return int(meta.get(f"{arch}.{key}", default))
        except ValueError:
            return default

    layers, heads = num("block_count"), num("attention.head_count") or 1
    kv_heads = num("attention.head_count_kv") or heads
    head_dim = num("attention.key_length") or num("embedding_length") // heads
    return 2 * layers * n_ctx * kv_heads * head_dim * 2


# --- catalogue ----------------------------------------------------------------------------


@dataclass
class ModelEntry:
    id: str
    path: Path
    info: dict[str, Any]
    verified: bool

    @property
    def installed(self) -> bool:
        return self.path.is_file()

    def shards(self) -> list[Path]:
        if match := SHARD.search(self.path.name):
            total, stem = match.group(2), self.path.name[: match.start()]
            return [self.path.with_name(f"{stem}-{i:05d}-of-{total}.gguf")
                    for i in range(1, int(total) + 1)]
        return [self.path]

    def size(self) -> int:
        return sum(p.stat().st_size for p in self.shards() if p.is_file())

    def public(self) -> dict[str, Any]:
        keep = ("name", "repo", "revision", "file", "quantization", "source_model", "license",
                "license_note", "uncensored", "uncensored_evidence", "recommended_ram_gb",
                "trained_context")
        return {
            "id": self.id,
            "installed": self.installed,
            "verified": self.verified,
            "size_bytes": self.size() if self.installed else self.info.get("size"),
            **{k: self.info.get(k) for k in keep},
        }


class Catalogue:
    """The verified registry plus any other .gguf files the operator put in the models folder."""

    def __init__(self, models_dir: Path):
        self.dir = models_dir
        self.dir.mkdir(parents=True, exist_ok=True)
        self.registry = json.loads(REGISTRY_PATH.read_text(encoding="utf-8"))["models"]

    def all(self) -> dict[str, ModelEntry]:
        entries = {m["id"]: ModelEntry(m["id"], self.dir / m["file"], m, True) for m in self.registry}
        known = {e.path.name for e in entries.values()}
        for path in sorted(self.dir.glob("*.gguf")):
            shard = SHARD.search(path.name)
            if path.name in known or (shard and shard.group(1) != "00001"):
                continue
            model_id = SHARD.sub("", path.name).removesuffix(".gguf")
            entries.setdefault(model_id, ModelEntry(model_id, path, {
                "name": model_id, "file": path.name, "chat_template": "auto",
                "uncensored_evidence": "Local file. Its origin and behaviour are not verified.",
            }, False))
        return entries

    def get(self, model_id: str) -> ModelEntry:
        try:
            return self.all()[model_id]
        except KeyError:
            raise APIError(404, f"Model '{model_id}' does not exist.",
                           code="model_not_found", param="model") from None


# --- download -----------------------------------------------------------------------------


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as f:
        while chunk := f.read(1 << 22):
            digest.update(chunk)
    return digest.hexdigest()


def download(entry: ModelEntry, progress: Callable[[int, int], None] = lambda done, total: None,
             attempts: int = 5, base_url: str = "https://huggingface.co") -> Path:
    """Fetch a registry model at its pinned revision. Resumable; the SHA-256 must match."""
    if entry.installed:
        return entry.path
    if not entry.verified:
        raise ModelError("Only models in backend/models.json can be downloaded.")

    info, total = entry.info, entry.info["size"]
    part = entry.path.with_name(entry.path.name + ".part")
    have = part.stat().st_size if part.exists() else 0
    free = shutil.disk_usage(entry.path.parent).free
    if free < total - have + 200_000_000:
        raise ModelError(f"Not enough disk space: {total - have:,} bytes needed, {free:,} free.")

    url = f"{base_url}/{info['repo']}/resolve/{info['revision']}/{info['file']}"
    last_error = ""
    for attempt in range(attempts):
        have = part.stat().st_size if part.exists() else 0
        if have > total:
            part.unlink()
            have = 0
        if have == total:
            break
        try:
            headers = {"Range": f"bytes={have}-"} if have else {}
            timeout = httpx.Timeout(30, read=60)
            with httpx.stream("GET", url, headers=headers, follow_redirects=True,
                              timeout=timeout) as response:
                response.raise_for_status()
                resumed = response.status_code == 206
                done = have if resumed else 0
                with part.open("ab" if resumed else "wb") as f:
                    for chunk in response.iter_bytes(1 << 20):
                        f.write(chunk)
                        done += len(chunk)
                        progress(done, total)
        except (httpx.HTTPError, OSError) as exc:
            last_error = f"{type(exc).__name__}: {exc}"
            log.warning("Download attempt %d of %d failed: %s", attempt + 1, attempts, last_error)
    if not part.exists() or part.stat().st_size != total:
        raise ModelError(f"Download did not complete. {last_error}".strip())
    if sha256_file(part) != info["sha256"]:
        part.unlink()
        raise ModelError("The downloaded file failed its SHA-256 check and was deleted.")
    part.rename(entry.path)
    return entry.path


# --- loading ------------------------------------------------------------------------------


class ChatTemplate:
    """Renders messages with the template inside the GGUF, or a named file in templates/.

    A template shipped in a model file is untrusted code, so it runs in Jinja's sandbox.
    """

    def __init__(self, source: str, bos: str, eos: str):
        env = ImmutableSandboxedEnvironment(
            trim_blocks=True, lstrip_blocks=True, extensions=[loopcontrols])
        env.globals["raise_exception"] = self._raise
        env.filters["tojson"] = lambda v, **kw: json.dumps(v, ensure_ascii=False)
        self._template = env.from_string(source)
        self._bos, self._eos = bos, eos
        self.reasoning = "</think>" in source

    @staticmethod
    def _raise(message: str) -> None:
        raise APIError(400, f"The chat template rejected these messages: {message}",
                       code="invalid_messages", param="messages")

    def render(self, messages: list[dict[str, str]], thinking: bool) -> str:
        prompt = self._template.render(
            messages=messages, bos_token=self._bos, eos_token=self._eos,
            add_generation_prompt=True, enable_thinking=thinking,
        )
        if self.reasoning and not thinking:
            # Close the reasoning block before the model starts, so it answers directly.
            head, tag, tail = prompt.rpartition("<think>")
            if not tag or "</think>" in tail or tail.strip():
                head = prompt
            if not prompt.rstrip().endswith("</think>"):
                prompt = head + "<think>\n\n</think>\n\n"
        return prompt


@dataclass
class LoadedModel:
    entry: ModelEntry
    llm: Any
    template: ChatTemplate
    n_ctx: int
    n_threads: int
    memory_estimate: int

    def close(self) -> None:
        self.llm.close()


def resolve_threads(configured: int) -> int:
    if configured:
        return configured
    available, physical = cpu_quota(), psutil.cpu_count(logical=False) or 1
    # Hyper-threads rarely help llama.cpp, but on tiny VMs every vCPU counts.
    return min(available, physical) if physical >= 4 else available


def estimate_memory(entry: ModelEntry, meta: dict[str, str], cfg: RuntimeConfig) -> int:
    compute_buffers = 150_000_000 + cfg.n_batch * 400_000
    return entry.size() + kv_cache_bytes(meta, cfg.n_ctx) + compute_buffers


class ModelManager:
    """Owns the llama.cpp instance. ``load`` and ``unload`` run on the inference thread only."""

    def __init__(self, settings: Settings):
        self.settings = settings
        self.catalogue = Catalogue(settings.models_dir)
        self.loaded: LoadedModel | None = None
        self.state = "idle"  # idle | loading | ready | error
        self.error: str | None = None
        self.epoch = 0  # increments whenever the loaded model changes
        # Guards the pointer while another thread is tokenising with it.
        self.pointer_lock = threading.RLock()
        self.downloads: dict[str, dict[str, Any]] = {}

    def load(self, cfg: RuntimeConfig) -> None:
        """Load ``cfg.active_model``. All cheap checks run before the old model is dropped."""
        import llama_cpp

        self.state, self.error = "loading", None
        try:
            entry = self.catalogue.get(cfg.active_model)
            if not entry.installed:
                raise ModelError(f"{entry.path.name} is not downloaded yet.")
            if missing := [p.name for p in entry.shards() if not p.is_file()]:
                raise ModelError(f"Missing model shards: {', '.join(missing)}")
            try:
                probe = llama_cpp.Llama(str(entry.path), vocab_only=True, verbose=False)
                meta = dict(probe.metadata)
                probe.close()
            except Exception as exc:
                raise ModelError(f"{entry.path.name} is not a GGUF this build can read: {exc}") from exc

            arch = meta.get("general.architecture", "")
            trained = int(meta.get(f"{arch}.context_length", 0) or 0)
            if trained and cfg.n_ctx > trained:
                raise ModelError(f"n_ctx {cfg.n_ctx} is above the model's limit of {trained}.")

            needed = estimate_memory(entry, meta, cfg)
            reclaimable = self.loaded.memory_estimate if self.loaded else 0
            available = memory_info()["available"] + reclaimable
            if self.settings.memory_check and needed > available:
                raise ModelError(
                    f"Not enough memory: needs about {needed / 1e9:.1f} GB, "
                    f"{available / 1e9:.1f} GB available. Lower n_ctx or pick a smaller model."
                )

            self.unload()
            threads = resolve_threads(cfg.n_threads)
            log.info("Loading %s (n_ctx=%d, threads=%d)", entry.id, cfg.n_ctx, threads)
            llm = llama_cpp.Llama(
                str(entry.path), n_ctx=cfg.n_ctx, n_batch=cfg.n_batch,
                n_threads=threads, n_threads_batch=threads, verbose=False,
            )
            try:
                template = self._template(entry, llm)
            except Exception as exc:
                llm.close()
                raise ModelError(f"Chat template problem: {exc}") from exc
            with self.pointer_lock:
                self.loaded = LoadedModel(entry, llm, template, llm.n_ctx(), threads, needed)
                self.epoch += 1
            self.state = "ready"
            log.info("Model %s is ready", entry.id)
        except Exception as exc:
            message = exc.message if isinstance(exc, APIError) else str(exc)
            self.error = message
            self.state = "ready" if self.loaded else "error"
            raise ModelError(message) from exc

    def unload(self) -> None:
        with self.pointer_lock:
            if self.loaded:
                self.loaded.close()
                self.loaded = None
                self.epoch += 1

    @staticmethod
    def _template(entry: ModelEntry, llm: Any) -> ChatTemplate:
        name = entry.info.get("chat_template", "auto")
        if name == "auto":
            source = llm.metadata.get("tokenizer.chat_template")
            if not source:
                raise ModelError("the GGUF has no built-in template; set chat_template in models.json")
        else:
            source = (TEMPLATE_DIR / f"{Path(name).name}.jinja").read_text(encoding="utf-8")

        def piece(token: int) -> str:
            return llm.detokenize([token], special=True).decode("utf-8", "replace") if token >= 0 else ""

        return ChatTemplate(source, piece(llm.token_bos()), piece(llm.token_eos()))

    # --- downloads (run in a worker thread) ---

    def download(self, model_id: str) -> None:
        entry = self.catalogue.get(model_id)
        job = self.downloads[model_id] = {
            "state": "downloading", "done": 0, "total": entry.info.get("size"), "error": None}

        def progress(done: int, total: int) -> None:
            job.update(done=done, total=total)

        try:
            download(entry, progress)
            job["state"] = "done"
        except Exception as exc:
            job.update(state="error", error=str(exc))
            raise
