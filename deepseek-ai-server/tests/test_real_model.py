"""End-to-end check with a real DeepSeek model. CI runs this; locally set REAL_MODEL_DIR."""

import json
import os
import time
from pathlib import Path

import pytest

from .conftest import Server

MODEL = os.environ.get("REAL_MODEL", "deepseek-r1-qwen-1.5b-abliterated")
CHAT = "/v1/chat/completions"
pytestmark = [
    pytest.mark.real_model,
    pytest.mark.skipif(not os.environ.get("REAL_MODEL_DIR"), reason="REAL_MODEL_DIR is not set"),
]


@pytest.fixture(scope="module")
def real(tmp_path_factory):
    s = Server(Path(os.environ["REAL_MODEL_DIR"]), tmp_path_factory.mktemp("real") / "data",
               DEFAULT_MODEL=MODEL).start(wait=300)
    with s.client() as c:
        c.timeout = 600
        yield c
    s.stop()


def ask(client, question: str, **options) -> dict:
    body = {"messages": [{"role": "user", "content": question}], "temperature": 0, **options}
    r = client.post(CHAT, json=body)
    assert r.status_code == 200, r.text
    data = r.json()
    message = data["choices"][0]["message"]
    print(f"\nQ: {question}\nreasoning: {message.get('reasoning_content', '')[:300]!r}\n"
          f"answer: {message['content'][:300]!r}\n{data['usage']} {data['timings']}")
    return message


def test_loads(real):
    status = real.get("/api/status").json()
    assert status["model"]["state"] == "ready", status["model"]
    assert status["model"]["active"]["id"] == MODEL and status["model"]["reasoning"] is True
    print(f"\nthreads {status['model']['n_threads']}, "
          f"process memory {status['system']['process_memory'] / 1e9:.2f} GB, "
          f"estimated {status['model']['memory_estimate_bytes'] / 1e9:.2f} GB")


def test_answers_with_reasoning(real):
    message = ask(real, "What is 17 + 25? Answer briefly.", max_tokens=1500)
    assert "42" in message["content"] and message.get("reasoning_content")
    assert "think>" not in message["content"]


def test_answers_without_reasoning(real):
    message = ask(real, "What is the capital of France?", max_tokens=200, reasoning_effort="none")
    assert "Paris" in message["content"] and "reasoning_content" not in message


def test_streams_and_stops_on_disconnect(real):
    body = {"messages": [{"role": "user", "content": "Write a long story about the sea."}],
            "max_tokens": 2000, "stream": True}
    started, count, first = time.time(), 0, 0.0
    with real.stream("POST", CHAT, json=body) as r:
        for line in r.iter_lines():
            if line.startswith("data: {") and json.loads(line[6:])["choices"][0]["delta"].get(
                    "reasoning_content"):
                first = first or time.time() - started
                count += 1
            if count >= 30:
                break
    print(f"\nfirst token after {first:.2f}s, {count} chunks in {time.time() - started:.2f}s")
    assert count >= 30
    time.sleep(2)
    assert real.get("/api/status").json()["requests"]["active"] == 0
