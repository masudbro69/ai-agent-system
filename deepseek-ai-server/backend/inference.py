"""Generation: one llama.cpp context, one inference thread, a bounded queue in front of it.

llama.cpp contexts are not thread-safe, so every call that touches one runs on a single worker
thread. Requests wait their turn on an asyncio lock; when the queue is full new ones get a 429
instead of piling up on a small CPU.
"""

from __future__ import annotations

import asyncio
import codecs
import logging
import secrets
import threading
import time
from collections.abc import AsyncIterator, Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from typing import Any

from .config import RuntimeConfig
from .errors import APIError
from .model_manager import ModelManager

log = logging.getLogger("deepseek.inference")

THINK_OPEN, THINK_CLOSE = "<think>", "</think>"


def _held_suffix(text: str, markers: list[str]) -> int:
    """Length of the longest suffix of ``text`` that could be the start of a marker."""
    longest = max((len(m) for m in markers), default=1) - 1
    for n in range(min(longest, len(text)), 0, -1):
        if any(m.startswith(text[-n:]) for m in markers):
            return n
    return 0


class ReasoningSplitter:
    """Separates ``<think>…</think>`` from the answer in a token stream."""

    def __init__(self, prompt_opened_think: bool):
        # R1 templates end the prompt with "<think>", so the output may start mid-thought.
        self._mode = "think" if prompt_opened_think else "start"
        self._buf = ""

    def feed(self, text: str, final: bool = False) -> list[tuple[str, str]]:
        self._buf += text
        out: list[tuple[str, str]] = []
        if self._mode == "start":
            lead = self._buf.lstrip()
            if lead.startswith(THINK_OPEN):
                self._mode, self._buf = "think", lead[len(THINK_OPEN):]
            elif THINK_OPEN.startswith(lead) and not final:
                return out
            else:
                self._mode = "answer"
        if self._mode == "think":
            before, tag, after = self._buf.partition(THINK_CLOSE)
            if tag:
                out.append(("reasoning", before))
                self._mode, self._buf = "gap", after
            else:
                keep = 0 if final else _held_suffix(self._buf, [THINK_CLOSE])
                cut = len(self._buf) - keep
                out.append(("reasoning", self._buf[:cut]))
                self._buf = self._buf[cut:]
        if self._mode == "gap":  # blank lines between the reasoning and the answer
            self._buf = self._buf.lstrip("\n")
            if self._buf:
                self._mode = "answer"
        if self._mode == "answer":
            out.append(("content", self._buf))
            self._buf = ""
        return [(kind, chunk) for kind, chunk in out if chunk]


class StopFilter:
    """Cuts the answer at the first stop string, even when it spans several tokens."""

    def __init__(self, stops: list[str]):
        self._stops = [s for s in stops if s]
        self._buf = ""
        self.hit = False

    def feed(self, text: str, final: bool = False) -> str:
        if self.hit:
            return ""
        self._buf += text
        found = [i for s in self._stops if (i := self._buf.find(s)) >= 0]
        if found:
            self.hit = True
            return self._buf[: min(found)]
        keep = 0 if final else _held_suffix(self._buf, self._stops)
        cut = len(self._buf) - keep
        out, self._buf = self._buf[:cut], self._buf[cut:]
        return out


@dataclass
class GenerationRequest:
    messages: list[dict[str, str]]
    temperature: float
    top_p: float
    top_k: int
    min_p: float
    repeat_penalty: float
    presence_penalty: float
    frequency_penalty: float
    max_tokens: int
    stop: list[str]
    seed: int | None
    thinking: bool
    auto_truncate: bool


@dataclass(eq=False)  # compared by identity, so jobs can live in a set
class Job:
    request: GenerationRequest
    tokens: list[int]
    max_tokens: int
    opened_think: bool
    epoch: int
    model_id: str
    owner: str
    deadline: float
    dropped_messages: int = 0
    created: float = field(default_factory=time.time)
    started: float = field(default_factory=time.monotonic)
    events: asyncio.Queue = field(default_factory=asyncio.Queue)
    cancelled: threading.Event = field(default_factory=threading.Event)
    task: asyncio.Task | None = None
    running: bool = False
    completion_tokens: int = 0
    first_token_at: float | None = None
    generation_s: float = 0.0
    outcome: str = "stop"

    def usage(self) -> dict[str, int]:
        return {
            "prompt_tokens": len(self.tokens),
            "completion_tokens": self.completion_tokens,
            "total_tokens": len(self.tokens) + self.completion_tokens,
        }

    def timings(self) -> dict[str, float | None]:
        first = (self.first_token_at - self.started) * 1000 if self.first_token_at else None
        # The first token belongs to prompt processing, so it is left out of the decode rate.
        decoded = self.completion_tokens - 1
        speed = decoded / self.generation_s if decoded > 0 and self.generation_s > 0 else None
        return {
            "first_token_ms": round(first, 1) if first is not None else None,
            "total_ms": round((time.monotonic() - self.started) * 1000, 1),
            "tokens_per_second": round(speed, 2) if speed else None,
        }


class Engine:
    def __init__(self, manager: ModelManager, get_config: Callable[[], RuntimeConfig],
                 on_finish: Callable[[Job], None]):
        self.manager = manager
        self._config = get_config
        self._on_finish = on_finish
        self._executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="inference")
        self._lock = asyncio.Lock()
        self.jobs: set[Job] = set()

    # --- model lifecycle ------------------------------------------------------------------

    async def load(self, cfg: RuntimeConfig) -> None:
        """Swap models after the current generation finishes. Raises ModelError on failure."""
        async with self._lock:
            await self._on_thread(self.manager.load, cfg)

    async def close(self) -> None:
        for job in list(self.jobs):
            self.abort(job)
        async with self._lock:
            await self._on_thread(self.manager.unload)
        self._executor.shutdown(wait=True)

    async def _on_thread(self, fn: Callable, *args: Any) -> Any:
        """Run on the inference thread, keeping our lock until it really finishes."""
        future = asyncio.get_running_loop().run_in_executor(self._executor, fn, *args)
        try:
            return await asyncio.shield(future)
        except asyncio.CancelledError:
            await asyncio.wait([future])
            raise

    # --- requests -------------------------------------------------------------------------

    @property
    def active(self) -> int:
        return sum(j.running for j in self.jobs)

    @property
    def queued(self) -> int:
        return len(self.jobs) - self.active

    async def submit(self, request: GenerationRequest, model: str | None, owner: str) -> Job:
        cfg = self._config()
        self._check_capacity(cfg)
        job = await asyncio.to_thread(self._prepare, request, model, owner, cfg)
        self._check_capacity(cfg)  # others may have queued while we were tokenising
        self.jobs.add(job)
        job.task = asyncio.create_task(self._run(job))
        # A task cancelled before its first step never reaches the cleanup in _run.
        job.task.add_done_callback(lambda _: self.jobs.discard(job))
        return job

    def _check_capacity(self, cfg: RuntimeConfig) -> None:
        if len(self.jobs) > cfg.max_queue:
            raise APIError(
                429, f"The server is busy: {self.active} running, {self.queued} waiting.",
                code="queue_full", type_="rate_limit_error", retry_after=10)

    def _prepare(self, req: GenerationRequest, model: str | None, owner: str,
                 cfg: RuntimeConfig) -> Job:
        """Render and tokenise, so bad requests fail before any response is sent."""
        with self.manager.pointer_lock:
            loaded = self.manager.loaded
            if loaded is None:
                detail = self.manager.error or "The model is still loading."
                raise APIError(503, detail, code="model_not_ready", retry_after=5)
            if model and model != loaded.entry.id:
                self.manager.catalogue.get(model)  # 404 if it does not exist at all
                raise APIError(
                    409, f"'{model}' is not the active model. Active: '{loaded.entry.id}'.",
                    code="model_not_active", param="model")

            messages = _merge_system(req.messages, cfg.system_prompt)
            dropped = 0
            while True:
                prompt = loaded.template.render(messages, req.thinking)
                tokens = loaded.llm.tokenize(prompt.encode(), add_bos=False, special=True)
                room = loaded.n_ctx - len(tokens)
                if room >= min(req.max_tokens, loaded.n_ctx // 4):
                    break
                start = 1 if messages[0]["role"] == "system" else 0
                if not req.auto_truncate or len(messages) - start <= 1:
                    if room >= 1:
                        break  # it fits, only with less space for the answer
                    raise APIError(
                        400, f"The messages use {len(tokens)} tokens but the context window is "
                        f"{loaded.n_ctx}. Shorten them or raise n_ctx.",
                        code="context_length_exceeded", param="messages")
                # Drop the oldest exchange: one message, plus the replies that belonged to it.
                del messages[start]
                dropped += 1
                while len(messages) - start > 1 and messages[start]["role"] != "user":
                    del messages[start]
                    dropped += 1

            return Job(
                request=req, tokens=tokens, max_tokens=min(req.max_tokens, room),
                opened_think=prompt.rstrip().endswith(THINK_OPEN), epoch=self.manager.epoch,
                model_id=loaded.entry.id, owner=owner,
                deadline=time.monotonic() + cfg.request_timeout_s, dropped_messages=dropped,
            )

    def abort(self, job: Job) -> None:
        """Stop a job. Safe to call at any time, including after it finished."""
        job.cancelled.set()
        # Once a job has left the queue its task is only saving usage, which must not be cut off.
        if job in self.jobs and not job.running and job.task:
            job.task.cancel()

    async def _run(self, job: Job) -> None:
        loop = asyncio.get_running_loop()

        def emit(kind: str, value: Any = None) -> None:
            loop.call_soon_threadsafe(job.events.put_nowait, (kind, value))

        try:
            async with asyncio.timeout(max(0, job.deadline - time.monotonic())) as limit:
                await self._lock.acquire()
                limit.reschedule(None)  # the inference thread enforces the deadline from here on
            try:
                job.running = True
                if job.epoch != self.manager.epoch:
                    raise APIError(503, "The model changed while this request was waiting.",
                                   code="model_changed", retry_after=1)
                await self._on_thread(self._generate, job, emit)
            finally:
                self._lock.release()
        except asyncio.CancelledError:
            job.outcome = "cancelled"
        except TimeoutError:
            job.outcome = "timeout"
        except APIError as exc:
            job.outcome = "error"
            emit("error", exc)
        except Exception:
            log.exception("Generation failed")
            job.outcome = "error"
            emit("error", APIError(500, "Generation failed. See the server log.",
                                   code="generation_failed"))
        finally:
            if job.outcome == "timeout":
                emit("error", APIError(504, "The request reached the server's time limit.",
                                       code="timeout"))
            self.jobs.discard(job)
            job.running = False
            emit("end")
            try:
                await asyncio.to_thread(self._on_finish, job)
            except Exception:
                log.exception("Could not record usage")

    def _generate(self, job: Job, emit: Callable[..., None]) -> None:
        import llama_cpp

        loaded = self.manager.loaded
        assert loaded is not None
        llm, req = loaded.llm, job.request

        def should_stop(_: Any = None) -> bool:
            return job.cancelled.is_set() or time.monotonic() > job.deadline

        if should_stop():
            job.outcome = "cancelled" if job.cancelled.is_set() else "timeout"
            return

        # Lets a cancel or timeout interrupt a long prompt, not only the gap between tokens.
        abort_hook = llama_cpp.ggml_abort_callback(should_stop)
        llama_cpp.llama_set_abort_callback(llm.ctx, abort_hook, None)

        decoder = codecs.getincrementaldecoder("utf-8")("replace")
        splitter = ReasoningSplitter(job.opened_think)
        stopper = StopFilter(req.stop)

        def push(text: str, final: bool = False) -> None:
            for kind, chunk in splitter.feed(text, final):
                if kind == "content":
                    chunk = stopper.feed(chunk)
                if chunk:
                    emit(kind, chunk)
            if final and (rest := stopper.feed("", final=True)):
                emit("content", rest)

        vocab = llama_cpp.llama_model_get_vocab(llm.model)
        llm.set_seed(req.seed if req.seed is not None else secrets.randbits(32))
        stream = llm.generate(
            job.tokens, temp=req.temperature, top_p=req.top_p, top_k=req.top_k, min_p=req.min_p,
            repeat_penalty=req.repeat_penalty, presence_penalty=req.presence_penalty,
            frequency_penalty=req.frequency_penalty,
        )
        job.outcome = "length"
        try:
            for token in stream:
                now = time.monotonic()
                if job.first_token_at is None:
                    job.first_token_at = now
                job.generation_s = now - job.first_token_at
                job.completion_tokens += 1
                if llama_cpp.llama_vocab_is_eog(vocab, token):
                    job.outcome = "stop"
                    break
                push(decoder.decode(llm.detokenize([token], special=True)))
                if stopper.hit:
                    job.outcome = "stop"
                    break
                if should_stop():
                    job.outcome = "cancelled" if job.cancelled.is_set() else "timeout"
                    break
                if job.completion_tokens >= job.max_tokens:
                    break
            push(decoder.decode(b"", final=True), final=True)
        except RuntimeError:
            llm.reset()  # an aborted decode leaves the KV cache half written
            if not should_stop():
                raise
            job.outcome = "cancelled" if job.cancelled.is_set() else "timeout"
        finally:
            stream.close()
            llama_cpp.llama_set_abort_callback(llm.ctx, llama_cpp.ggml_abort_callback(0), None)


async def job_events(job: Job, heartbeat_s: float) -> AsyncIterator[tuple[str, Any]]:
    """Yield a job's events, plus ("ping", None) whenever it has been quiet for a while."""
    while True:
        try:
            event = await asyncio.wait_for(job.events.get(), heartbeat_s)
        except TimeoutError:
            yield "ping", None
            continue
        if event[0] == "end":
            return
        yield event


def _merge_system(messages: list[dict[str, str]], default: str) -> list[dict[str, str]]:
    """Fold system messages into one, because R1 templates only keep the last.

    A system message in the request replaces the server's default prompt.
    """
    system = "\n\n".join(m["content"] for m in messages if m["role"] == "system") or default
    rest = [m for m in messages if m["role"] != "system"]
    return ([{"role": "system", "content": system}] if system else []) + rest
