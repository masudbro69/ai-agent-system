"""HTTP API.  Run with:  python -m backend"""

from __future__ import annotations

import asyncio
import json
import logging
import time
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

import psutil
from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import ValidationError
from starlette.exceptions import HTTPException as StarletteHTTPException

from . import auth, schemas
from .auth import Principal, limit_completions, require_admin, require_user
from .config import RuntimeConfig, Settings, get_settings
from .database import Database
from .errors import APIError
from .inference import Engine, GenerationRequest, Job, job_events
from .model_manager import ModelError, ModelManager, memory_info

log = logging.getLogger("deepseek")

# Cloudflare gives up on a response that stays silent for about 100 seconds.
HEARTBEAT_S = 10


class BodyLimit:
    """Reject oversized bodies while they arrive, whether or not Content-Length is honest."""

    def __init__(self, app: Any, limit: int):
        self.app, self.limit = app, limit

    async def __call__(self, scope: dict, receive: Any, send: Any) -> None:
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        seen = 0

        async def limited() -> dict:
            nonlocal seen
            message = await receive()
            seen += len(message.get("body", b""))
            if seen > self.limit:
                # FastAPI turns any other exception raised while reading a body into a 400.
                raise HTTPException(413, f"The request body is over {self.limit:,} bytes.")
            return message

        await self.app(scope, limited, send)


def load_runtime(settings: Settings, db: Database) -> RuntimeConfig:
    defaults = RuntimeConfig.from_settings(settings)
    try:
        return RuntimeConfig(**{**defaults.model_dump(), **(db.get_setting("runtime") or {})})
    except ValidationError as exc:
        log.warning("Stored configuration is invalid, using defaults: %s", exc)
        return defaults


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or get_settings()
    logging.basicConfig(level=settings.log_level.upper(),
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        state = app.state
        state.db = Database(settings.data_dir / "server.db")
        state.runtime = load_runtime(settings, state.db)
        state.limiter = auth.RateLimiter()
        state.manager = ModelManager(settings)
        state.started = time.time()
        state.process = psutil.Process()
        psutil.cpu_percent()  # the first reading is always 0, so take it now
        state.config_lock = asyncio.Lock()
        state.background = set()

        def record(job: Job) -> None:
            timings = job.timings()
            state.db.record_usage(
                created_at=job.created, owner=job.owner, model=job.model_id, outcome=job.outcome,
                prompt_tokens=len(job.tokens), completion_tokens=job.completion_tokens, **timings)

        state.engine = Engine(state.manager, lambda: state.runtime, record)

        async def first_load() -> None:
            try:
                entry = state.manager.catalogue.get(state.runtime.active_model)
                if settings.auto_download and not entry.installed:
                    log.info("Downloading %s", entry.id)
                    await asyncio.to_thread(state.manager.download, entry.id)
                await state.engine.load(state.runtime)
            except (ModelError, APIError) as exc:
                # Stay up: the dashboard can show the problem and fix it.
                state.manager.state, state.manager.error = "error", str(exc)
                log.error("The model did not load: %s", exc)

        spawn(app, first_load())
        yield
        for task in list(state.background):
            task.cancel()
        await state.engine.close()
        state.db.close()

    app = FastAPI(title="DeepSeek AI Server", version="1.0.0", lifespan=lifespan,
                  docs_url=None, redoc_url=None)
    app.state.settings = settings

    app.add_middleware(BodyLimit, limit=settings.max_body_bytes)
    if settings.cors_origin_list:
        app.add_middleware(
            CORSMiddleware, allow_origins=settings.cors_origin_list, allow_credentials=False,
            allow_methods=["GET", "POST", "PATCH", "DELETE"],
            allow_headers=["Authorization", "Content-Type"], expose_headers=["Retry-After"])

    csp = ("default-src 'self'; img-src 'self' data:; object-src 'none'; base-uri 'none'; "
           f"form-action 'self'; frame-ancestors {settings.frame_ancestors}")

    @app.middleware("http")
    async def security_headers(request: Request, call_next: Any) -> Any:
        response = await call_next(request)
        response.headers.setdefault("Content-Security-Policy", csp)
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("Referrer-Policy", "no-referrer")
        if request.url.path.startswith(("/api", "/v1")):
            response.headers.setdefault("Cache-Control", "no-store")
        else:
            response.headers.setdefault("Cache-Control", "no-cache")
        return response

    add_error_handlers(app)
    add_openai_routes(app)
    add_admin_routes(app)
    add_conversation_routes(app)
    if settings.frontend_dir.is_dir():
        app.mount("/", StaticFiles(directory=settings.frontend_dir, html=True), name="frontend")
    return app


def spawn(app: FastAPI, coro: Any) -> None:
    task = asyncio.create_task(coro)
    app.state.background.add(task)
    task.add_done_callback(app.state.background.discard)


# --- errors -------------------------------------------------------------------------------


def add_error_handlers(app: FastAPI) -> None:
    @app.exception_handler(APIError)
    async def api_error(_: Request, exc: APIError) -> JSONResponse:
        headers = {"Retry-After": str(exc.retry_after)} if exc.retry_after else None
        return JSONResponse(exc.body(), exc.status, headers=headers)

    @app.exception_handler(RequestValidationError)
    async def invalid(_: Request, exc: RequestValidationError) -> JSONResponse:
        first = exc.errors()[0]
        param = ".".join(str(p) for p in first["loc"] if p != "body") or None
        message = first["msg"].removeprefix("Value error, ")
        error = APIError(400, f"{param}: {message}" if param else message,
                         code="invalid_request", param=param)
        return JSONResponse(error.body(), 400)

    @app.exception_handler(StarletteHTTPException)
    async def http_error(_: Request, exc: StarletteHTTPException) -> JSONResponse:
        code = "request_too_large" if exc.status_code == 413 else "http_error"
        error = APIError(exc.status_code, str(exc.detail), code=code)
        return JSONResponse(error.body(), exc.status_code, headers=exc.headers)

    @app.exception_handler(Exception)
    async def unexpected(_: Request, exc: Exception) -> JSONResponse:
        log.error("Unhandled error", exc_info=exc)
        return JSONResponse(APIError(500, "Internal server error.", code="internal_error").body(), 500)


# --- OpenAI-compatible API ----------------------------------------------------------------


def to_generation(body: schemas.ChatCompletionRequest, cfg: RuntimeConfig) -> GenerationRequest:
    def pick(name: str) -> Any:
        value = getattr(body, name)
        return getattr(cfg, name) if value is None else value

    effort = body.reasoning_effort
    return GenerationRequest(
        messages=[m.flat() for m in body.messages],
        temperature=pick("temperature"), top_p=pick("top_p"), top_k=pick("top_k"),
        min_p=pick("min_p"), repeat_penalty=pick("repeat_penalty"),
        presence_penalty=body.presence_penalty, frequency_penalty=body.frequency_penalty,
        max_tokens=body.max_completion_tokens or body.max_tokens or cfg.max_tokens,
        stop=[body.stop] if isinstance(body.stop, str) else body.stop or [],
        seed=body.seed, thinking=cfg.thinking if effort is None else effort != "none",
        auto_truncate=body.truncation == "auto",
    )


def add_openai_routes(app: FastAPI) -> None:
    @app.get("/v1/models")
    def list_models(request: Request, _: Principal = Depends(require_user)) -> dict:
        manager: ModelManager = request.app.state.manager
        loaded = manager.loaded
        return {"object": "list", "data": [
            {
                "id": e.id, "object": "model", "created": int(e.path.stat().st_mtime),
                "owned_by": (e.info.get("repo") or "local").split("/")[0],
                "active": bool(loaded and loaded.entry.id == e.id),
                "details": e.public(),
            }
            for e in manager.catalogue.all().values() if e.installed
        ]}

    @app.post("/v1/chat/completions")
    async def chat(body: schemas.ChatCompletionRequest, request: Request,
                   who: Principal = Depends(limit_completions)) -> Any:
        engine: Engine = request.app.state.engine
        job = await engine.submit(to_generation(body, request.app.state.runtime), body.model, who.id)
        completion_id = "chatcmpl-" + uuid.uuid4().hex
        if body.stream:
            include_usage = bool(body.stream_options and body.stream_options.include_usage)
            return StreamingResponse(
                stream_chunks(engine, job, completion_id, include_usage),
                media_type="text/event-stream",
                headers={"Cache-Control": "no-cache, no-transform", "X-Accel-Buffering": "no"})
        return await collect(engine, job, completion_id, request)


def finish_reason(job: Job) -> str:
    return "length" if job.outcome == "length" else "stop"


async def stream_chunks(engine: Engine, job: Job, cid: str, include_usage: bool) -> AsyncIterator[str]:
    base = {"id": cid, "object": "chat.completion.chunk", "created": int(job.created),
            "model": job.model_id}

    def frame(data: dict) -> str:
        return f"data: {json.dumps(data, ensure_ascii=False)}\n\n"

    def chunk(delta: dict, reason: str | None = None) -> str:
        return frame({**base, "choices": [
            {"index": 0, "delta": delta, "logprobs": None, "finish_reason": reason}]})

    try:
        yield chunk({"role": "assistant", "content": ""})
        async for kind, value in job_events(job, HEARTBEAT_S):
            if kind == "ping":
                yield ": waiting\n\n"
            elif kind == "content":
                yield chunk({"content": value})
            elif kind == "reasoning":
                yield chunk({"reasoning_content": value})
            elif kind == "error":
                yield frame(value.body())
                yield "data: [DONE]\n\n"
                return
        yield chunk({}, finish_reason(job))
        if include_usage:
            yield frame({**base, "choices": [], "usage": job.usage(), "timings": job.timings(),
                         "dropped_messages": job.dropped_messages})
        yield "data: [DONE]\n\n"
    finally:
        engine.abort(job)  # the client may have left; harmless once the job is done


async def collect(engine: Engine, job: Job, cid: str, request: Request) -> dict:
    parts: dict[str, list[str]] = {"content": [], "reasoning": []}
    try:
        async for kind, value in job_events(job, heartbeat_s=1):
            if kind == "ping":
                if await request.is_disconnected():
                    raise APIError(499, "The client closed the request.", code="client_closed")
            elif kind == "error":
                raise value
            else:
                parts[kind].append(value)
    finally:
        engine.abort(job)
    if job.outcome == "cancelled":
        raise APIError(503, "The server is shutting down.", code="cancelled")
    message = {"role": "assistant", "content": "".join(parts["content"])}
    if parts["reasoning"]:
        message["reasoning_content"] = "".join(parts["reasoning"])
    return {
        "id": cid, "object": "chat.completion", "created": int(job.created), "model": job.model_id,
        "choices": [{"index": 0, "message": message, "logprobs": None,
                     "finish_reason": finish_reason(job)}],
        "usage": job.usage(), "timings": job.timings(), "dropped_messages": job.dropped_messages,
    }


# --- status, config, keys, models ----------------------------------------------------------


def add_admin_routes(app: FastAPI) -> None:
    @app.get("/health")
    def health(request: Request) -> JSONResponse:
        """Public, for uptime checks. 503 only when the model has failed to load."""
        state = request.app.state.manager.state
        return JSONResponse({"status": "error" if state == "error" else "ok", "model": state},
                            503 if state == "error" else 200)

    @app.get("/api/me")
    def me(who: Principal = Depends(require_user)) -> dict:
        return {"id": who.id, "name": who.name, "role": who.role}

    @app.get("/api/status")
    def status(request: Request, who: Principal = Depends(require_user)) -> dict:
        s = request.app.state
        manager, engine, cfg = s.manager, s.engine, s.runtime
        loaded = manager.loaded
        result: dict[str, Any] = {
            "server": {"version": app.version, "uptime_s": round(time.time() - s.started)},
            "model": {
                "state": manager.state,
                "active": loaded.entry.public() if loaded else None,
                "n_ctx": loaded.n_ctx if loaded else None,
                "reasoning": loaded.template.reasoning if loaded else None,
            },
            "requests": {"active": engine.active, "queued": engine.queued, "max_queue": cfg.max_queue},
            "defaults": cfg.model_dump(include={
                "temperature", "top_p", "max_tokens", "thinking"}),
        }
        if who.is_admin:
            memory = memory_info()
            result["model"].update(
                error=manager.error, configured=cfg.active_model,
                n_threads=loaded.n_threads if loaded else None,
                memory_estimate_bytes=loaded.memory_estimate if loaded else None)
            result["system"] = {
                "cpu_percent": psutil.cpu_percent(), "cpu_count": psutil.cpu_count(),
                "memory_total": memory["total"], "memory_available": memory["available"],
                "process_memory": s.process.memory_info().rss,
            }
            result["usage"] = s.db.usage_summary()
        return result

    @app.get("/api/config")
    def read_config(request: Request, _: Principal = Depends(require_admin)) -> dict:
        return request.app.state.runtime.model_dump()

    @app.post("/api/config")
    async def write_config(changes: dict[str, Any], request: Request,
                           _: Principal = Depends(require_admin)) -> dict:
        """Partial update. If the model has to reload, waits for it and rolls back on failure."""
        s = request.app.state
        async with s.config_lock:
            old: RuntimeConfig = s.runtime
            try:
                new = RuntimeConfig(**{**old.model_dump(), **changes})
            except ValidationError as exc:
                first = exc.errors()[0]
                param = ".".join(map(str, first["loc"])) or None
                raise APIError(400, f"{param}: {first['msg']}", code="invalid_config",
                               param=param) from None
            reload = old.needs_reload(new) or s.manager.loaded is None
            if reload:
                s.manager.catalogue.get(new.active_model)
                try:
                    await s.engine.load(new)
                except ModelError as exc:
                    await restore_model(s, old, str(exc))
                    raise APIError(409, f"Configuration not changed. {exc}",
                                   code="model_load_failed") from None
            s.runtime = new
            await asyncio.to_thread(s.db.set_setting, "runtime", new.model_dump())
        return {**new.model_dump(), "reloaded": reload}

    async def restore_model(s: Any, old: RuntimeConfig, reason: str) -> None:
        """Most failures leave the old model loaded. If it was already dropped, load it again."""
        if s.manager.loaded is None:
            try:
                await s.engine.load(old)
            except ModelError as exc:
                log.error("Could not restore %s: %s", old.active_model, exc)
                return
        s.manager.error = reason

    @app.get("/api/models")
    def all_models(request: Request, _: Principal = Depends(require_admin)) -> dict:
        m: ModelManager = request.app.state.manager
        return {"models": [{**e.public(), "download": m.downloads.get(e.id)}
                           for e in m.catalogue.all().values()]}

    @app.post("/api/models/{model_id}/download", status_code=202)
    async def start_download(model_id: str, request: Request,
                             _: Principal = Depends(require_admin)) -> dict:
        manager: ModelManager = request.app.state.manager
        entry = manager.catalogue.get(model_id)
        if any(d["state"] == "downloading" for d in manager.downloads.values()):
            raise APIError(409, "Another download is already running.", code="download_running")
        if not entry.verified or entry.installed:
            raise APIError(409, "This model is already installed.", code="already_installed")
        manager.downloads[model_id] = {
            "state": "downloading", "done": 0, "total": entry.info["size"], "error": None}

        async def run() -> None:
            try:
                await asyncio.to_thread(manager.download, model_id)
            except Exception as exc:
                log.error("Download of %s failed: %s", model_id, exc)

        spawn(app, run())
        return {"id": model_id, "download": manager.downloads[model_id]}

    @app.get("/api/keys")
    def list_keys(request: Request, _: Principal = Depends(require_admin)) -> dict:
        return {"keys": request.app.state.db.list_keys()}

    @app.post("/api/keys", status_code=201)
    def create_key(body: schemas.NewKey, request: Request,
                   _: Principal = Depends(require_admin)) -> dict:
        key, key_hash, hint = auth.generate_key()
        row = request.app.state.db.add_key(body.name.strip() or "Unnamed", body.role, key_hash, hint)
        return {**row, "key": key}

    @app.delete("/api/keys/{key_id}")
    def delete_key(key_id: str, request: Request, _: Principal = Depends(require_admin)) -> dict:
        if not request.app.state.db.delete_key(key_id):
            raise APIError(404, "No such key.", code="not_found")
        return {"deleted": True}


# --- conversations -------------------------------------------------------------------------


def add_conversation_routes(app: FastAPI) -> None:
    missing = APIError(404, "No such conversation.", code="not_found")

    @app.get("/api/conversations")
    def index(request: Request, who: Principal = Depends(require_user)) -> dict:
        return {"conversations": request.app.state.db.list_conversations(who.id)}

    @app.post("/api/conversations", status_code=201)
    def create(body: schemas.NewConversation, request: Request,
               who: Principal = Depends(require_user)) -> dict:
        return request.app.state.db.create_conversation(who.id, body.title, body.system_prompt)

    @app.get("/api/conversations/{cid}")
    def read(cid: str, request: Request, who: Principal = Depends(require_user)) -> dict:
        if conv := request.app.state.db.get_conversation(who.id, cid):
            return conv
        raise missing

    @app.patch("/api/conversations/{cid}")
    def edit(cid: str, body: schemas.EditConversation, request: Request,
             who: Principal = Depends(require_user)) -> dict:
        db: Database = request.app.state.db
        if not db.update_conversation(who.id, cid, **body.model_dump(exclude_none=True)):
            raise missing
        return db.get_conversation(who.id, cid)  # type: ignore[return-value]

    @app.delete("/api/conversations/{cid}")
    def delete(cid: str, request: Request, who: Principal = Depends(require_user)) -> dict:
        if not request.app.state.db.delete_conversation(who.id, cid):
            raise missing
        return {"deleted": True}

    @app.post("/api/conversations/{cid}/messages", status_code=201)
    def add(cid: str, body: schemas.NewMessage, request: Request,
            who: Principal = Depends(require_user)) -> dict:
        row = request.app.state.db.add_message(
            who.id, cid, body.role, body.content, body.reasoning, body.meta)
        if row is None:
            raise missing
        return row

    @app.delete("/api/conversations/{cid}/messages/{message_id}")
    def truncate(cid: str, message_id: str, request: Request,
                 who: Principal = Depends(require_user)) -> dict:
        """Delete this message and everything after it."""
        removed = request.app.state.db.truncate_from(who.id, cid, message_id)
        if not removed:
            raise APIError(404, "No such message.", code="not_found")
        return {"deleted": removed}


def __getattr__(name: str) -> Any:
    # Build the app only when a server asks for it, so importing this module needs no secrets.
    if name == "app":
        globals()["app"] = create_app()
        return globals()["app"]
    raise AttributeError(name)
