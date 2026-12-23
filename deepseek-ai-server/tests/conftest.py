"""Every API test talks to a real server process over HTTP, running real llama.cpp."""

from __future__ import annotations

import os
import socket
import subprocess
import sys
import time
from pathlib import Path

import httpx
import pytest

from .make_test_model import build

ROOT = Path(__file__).resolve().parent.parent
ADMIN_KEY = "sk-admin-for-tests-only-0123456789"


class Server:
    def __init__(self, models: Path, data: Path, **env: str):
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            self.port = s.getsockname()[1]
        self.url = f"http://127.0.0.1:{self.port}"
        self.log = data.parent / f"{data.name}.log"
        self.env = {
            **{k: v for k, v in os.environ.items() if k in ("PATH", "HOME", "LANG", "LD_LIBRARY_PATH")},
            "ADMIN_API_KEY": ADMIN_KEY, "MODELS_DIR": str(models), "DATA_DIR": str(data),
            "DEFAULT_MODEL": "test-fixture", "PORT": str(self.port), **env,
        }
        self.process: subprocess.Popen | None = None

    def start(self, wait: float = 30) -> Server:
        with self.log.open("ab") as log:
            self.process = subprocess.Popen(
                [sys.executable, "-m", "backend"], cwd=ROOT, env=self.env, stdout=log, stderr=subprocess.STDOUT)
        deadline = time.time() + wait
        while time.time() < deadline:
            if self.process.poll() is not None:
                raise RuntimeError(f"server exited: {self.log.read_text()[-2000:]}")
            try:
                if httpx.get(self.url + "/health").json()["model"] in ("ready", "error"):
                    return self
            except httpx.TransportError:
                pass
            time.sleep(0.1)
        raise RuntimeError(f"server not ready: {self.log.read_text()[-2000:]}")

    def stop(self) -> int:
        assert self.process
        self.process.terminate()
        return self.process.wait(20)

    def client(self, key: str | None = ADMIN_KEY) -> httpx.Client:
        headers = {"Authorization": f"Bearer {key}"} if key else {}
        return httpx.Client(base_url=self.url, headers=headers, timeout=60)


@pytest.fixture(scope="session")
def models_dir(tmp_path_factory: pytest.TempPathFactory) -> Path:
    path = tmp_path_factory.mktemp("models")
    build(path / "test-fixture.gguf")
    build(path / "test-fixture-endless.gguf", endless=True)
    (path / "broken.gguf").write_bytes(b"GGUF but not really" * 50)
    return path


@pytest.fixture
def make_server(models_dir: Path, tmp_path: Path):
    servers: list[Server] = []

    def make(**env: str) -> Server:
        server = Server(models_dir, tmp_path / "data", **env)
        servers.append(server)
        return server

    yield make
    for server in servers:
        if server.process and server.process.poll() is None:
            server.stop()


@pytest.fixture(scope="module")
def server(models_dir: Path, tmp_path_factory: pytest.TempPathFactory):
    s = Server(models_dir, tmp_path_factory.mktemp("shared") / "data").start()
    with s.client() as c:
        c.post("/api/config", json={"rate_limit_rpm": 10_000}).raise_for_status()
    yield s
    s.stop()


@pytest.fixture
def admin(server: Server):
    with server.client() as c:
        yield c
