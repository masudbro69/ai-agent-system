import json
import threading
import time

import httpx
import openai
import pytest

from .conftest import ADMIN_KEY
from .make_test_model import ANSWER, REASONING

HELLO = [{"role": "user", "content": "Hello"}]
CHAT = "/v1/chat/completions"


def sse(client: httpx.Client, body: dict) -> list:
    with client.stream("POST", CHAT, json={**body, "stream": True}) as r:
        assert r.status_code == 200, r.read()
        assert r.headers["content-type"].startswith("text/event-stream")
        lines = [x[6:] for x in r.iter_lines() if x.startswith("data: ")]
    return [x if x == "[DONE]" else json.loads(x) for x in lines]


def joined(events: list, field: str) -> str:
    return "".join(e["choices"][0]["delta"].get(field, "") for e in events
                   if isinstance(e, dict) and e.get("choices"))


def wait_until(check, seconds=5):
    end = time.time() + seconds
    while time.time() < end:
        if check():
            return True
        time.sleep(0.05)
    return False


# --- health, models, frontend ---------------------------------------------------------------


def test_health_is_public(server):
    r = httpx.get(server.url + "/health")
    assert r.status_code == 200 and r.json() == {"status": "ok", "model": "ready"}


def test_models_lists_only_installed(admin):
    data = {m["id"]: m for m in admin.get("/v1/models").json()["data"]}
    assert data["test-fixture"]["active"] is True
    assert data["test-fixture"]["details"]["uncensored"] is None  # unknown file, so no claim
    assert not any(i.startswith("deepseek-") for i in data)


def test_frontend_and_security_headers(server):
    r = httpx.get(server.url + "/")
    assert r.status_code == 200 and "<html" in r.text
    assert "default-src 'self'" in r.headers["content-security-policy"]
    assert r.headers["x-content-type-options"] == "nosniff"


# --- completions ------------------------------------------------------------------------------


def test_completion(admin):
    r = admin.post(CHAT, json={"model": "test-fixture", "messages": HELLO}).json()
    message, usage = r["choices"][0]["message"], r["usage"]
    assert message["content"] == ANSWER
    assert message["reasoning_content"] == REASONING
    assert r["choices"][0]["finish_reason"] == "stop"
    assert usage["prompt_tokens"] > 0
    assert usage["total_tokens"] == usage["prompt_tokens"] + usage["completion_tokens"]


def test_streaming_matches_non_streaming(admin):
    events = sse(admin, {"messages": HELLO, "stream_options": {"include_usage": True}})
    assert events[-1] == "[DONE]"
    assert joined(events, "content") == ANSWER  # multi-byte characters are never cut
    assert joined(events, "reasoning_content") == REASONING
    assert len(events) > 40  # really token by token
    assert events[-2]["usage"]["completion_tokens"] > 40
    assert events[-3]["choices"][0]["finish_reason"] == "stop"


def test_thinking_can_be_turned_off(admin):
    r = admin.post(CHAT, json={"messages": HELLO, "reasoning_effort": "none"}).json()
    assert r["choices"][0]["message"] == {"role": "assistant", "content": ANSWER}


def test_max_tokens(admin):
    r = admin.post(CHAT, json={"messages": HELLO, "max_tokens": 5}).json()
    assert r["usage"]["completion_tokens"] == 5
    assert r["choices"][0]["finish_reason"] == "length"


def test_stop_string_across_tokens(admin):
    body = {"messages": HELLO, "stop": ["hand-built GGUF"]}
    content = admin.post(CHAT, json=body).json()["choices"][0]["message"]["content"]
    assert content == ANSWER.split("hand-built GGUF")[0]
    assert joined(sse(admin, body), "content") == content


def test_official_openai_client(server):
    with openai.OpenAI(api_key=ADMIN_KEY, base_url=server.url + "/v1") as client:
        assert "test-fixture" in [m.id for m in client.models.list()]
        r = client.chat.completions.create(
            model="test-fixture", messages=HELLO, temperature=0.2, top_p=0.9)
        assert r.choices[0].message.content == ANSWER
        chunks = client.chat.completions.create(model="test-fixture", messages=HELLO, stream=True)
        assert "".join(c.choices[0].delta.content or "" for c in chunks if c.choices) == ANSWER


def test_repeated_prompt_reuses_the_cache_correctly(admin):
    for _ in range(3):
        r = admin.post(CHAT, json={"messages": HELLO}).json()
        assert r["choices"][0]["message"]["content"] == ANSWER


# --- invalid requests ---------------------------------------------------------------------------


@pytest.mark.parametrize("body", [
    {},
    {"messages": []},
    {"messages": [{"role": "wizard", "content": "x"}]},
    {"messages": [{"role": "system", "content": "only a system message"}]},
    {"messages": [{"role": "user", "content": [{"type": "image_url", "image_url": {"url": "x"}}]}]},
    {"messages": HELLO, "temperature": 9},
    {"messages": HELLO, "top_p": 0},
    {"messages": HELLO, "max_tokens": 0},
    {"messages": HELLO, "n": 2},
    {"messages": HELLO, "tools": [{"type": "function"}]},
    {"messages": HELLO, "response_format": {"type": "json_object"}},
])
def test_invalid_bodies(admin, body):
    r = admin.post(CHAT, json=body)
    assert r.status_code == 400
    assert r.json()["error"]["type"] == "invalid_request_error"


def test_malformed_json(admin):
    r = admin.post(CHAT, content=b"{nope", headers={"content-type": "application/json"})
    assert r.status_code == 400 and "error" in r.json()


def test_unknown_and_inactive_models(admin):
    assert admin.post(CHAT, json={"model": "gpt-9", "messages": HELLO}).status_code == 404
    r = admin.post(CHAT, json={"model": "test-fixture-endless", "messages": HELLO})
    assert r.status_code == 409 and r.json()["error"]["code"] == "model_not_active"


def test_context_overflow_and_truncation(admin):
    long = {"role": "user", "content": "word " * 2000}
    r = admin.post(CHAT, json={"messages": [long]})
    assert r.status_code == 400 and r.json()["error"]["code"] == "context_length_exceeded"
    history = [long, {"role": "assistant", "content": "ok"}, *HELLO]
    assert admin.post(CHAT, json={"messages": history}).status_code == 400
    r = admin.post(CHAT, json={"messages": history, "truncation": "auto"}).json()
    assert r["dropped_messages"] == 2 and r["choices"][0]["message"]["content"] == ANSWER


def test_oversized_body(admin):
    r = admin.post(CHAT, json={"messages": [{"role": "user", "content": "x" * 2_100_000}]})
    assert r.status_code == 413 and r.json()["error"]["code"] == "request_too_large"


# --- authentication -------------------------------------------------------------------------------


@pytest.mark.parametrize("path", [
    "/v1/models", "/api/me", "/api/status", "/api/config", "/api/models", "/api/keys",
    "/api/conversations"])
def test_everything_needs_a_key(server, path):
    with server.client(None) as anonymous:
        assert anonymous.get(path).status_code == 401


def test_key_lifecycle_and_roles(server, admin):
    made = admin.post("/api/keys", json={"name": "Phone"}).json()
    assert made["key"].startswith("sk-ds-")
    listing = admin.get("/api/keys").text
    assert "Phone" in listing and made["key"] not in listing
    with server.client(made["key"]) as user:
        assert user.get("/api/me").json()["role"] == "user"
        assert user.post(CHAT, json={"messages": HELLO}).status_code == 200
        for method, path in [("GET", "/api/config"), ("POST", "/api/config"), ("GET", "/api/keys"),
                             ("POST", "/api/keys"), ("DELETE", "/api/keys/x"), ("GET", "/api/models"),
                             ("POST", "/api/models/x/download")]:
            assert user.request(method, path, json={"name": "x"}).status_code == 403, path
        status = user.get("/api/status").json()
        assert "system" not in status and "usage" not in status
        assert admin.delete(f"/api/keys/{made['id']}").json() == {"deleted": True}
        assert user.get("/api/me").status_code == 401


def test_conversations_are_private_to_their_key(server, admin):
    key = admin.post("/api/keys", json={"name": "Other"}).json()["key"]
    conv = admin.post("/api/conversations", json={"title": "Mine"}).json()
    url = f"/api/conversations/{conv['id']}"
    message = admin.post(f"{url}/messages", json={"role": "user", "content": "secret"}).json()
    with server.client(key) as other:
        assert other.get("/api/conversations").json() == {"conversations": []}
        assert other.get(url).status_code == 404
        assert other.patch(url, json={"title": "Hacked"}).status_code == 404
        assert other.post(f"{url}/messages", json={"role": "user", "content": "x"}).status_code == 404
        assert other.delete(f"{url}/messages/{message['id']}").status_code == 404
        assert other.delete(url).status_code == 404
    assert admin.get(url).json()["messages"][0]["content"] == "secret"


def test_conversation_editing(admin):
    conv = admin.post("/api/conversations", json={"title": "A"}).json()
    url = f"/api/conversations/{conv['id']}"
    ids = [admin.post(f"{url}/messages", json={"role": r, "content": c, "meta": {"n": 1}}).json()["id"]
           for r, c in [("user", "q1"), ("assistant", "a1"), ("user", "q2"), ("assistant", "a2")]]
    nasty = "'; DROP TABLE messages; --"
    assert admin.patch(url, json={"title": nasty}).status_code == 200
    assert admin.delete(f"{url}/messages/{ids[2]}").json() == {"deleted": 2}
    after = admin.get(url).json()
    assert [m["content"] for m in after["messages"]] == ["q1", "a1"]
    assert after["title"] == nasty
    assert admin.delete(url).status_code == 200 and admin.get(url).status_code == 404


def test_repeated_bad_keys_are_throttled_but_good_ones_work(make_server):
    s = make_server().start()
    with s.client("sk-wrong") as bad, s.client() as good:
        codes = [bad.get("/v1/models").status_code for _ in range(25)]
        assert codes[0] == 401 and codes[-1] == 429
        assert good.get("/v1/models").status_code == 200


def test_gateway_secret(make_server):
    secret = "g" * 32
    s = make_server(GATEWAY_SECRET=secret).start()
    with s.client() as c:
        assert c.get("/health").status_code == 200
        assert c.get("/v1/models").status_code == 403
        assert c.get("/v1/models", headers={"X-Gateway-Secret": secret}).status_code == 200
    with s.client("sk-wrong") as bad:  # each visitor behind the gateway has a separate budget
        visitor = [{"X-Gateway-Secret": secret, "X-Client-IP": ip} for ip in ("203.0.113.1", "203.0.113.2")]
        codes = [bad.get("/v1/models", headers=visitor[0]).status_code for _ in range(21)]
        assert codes[0] == 401 and codes[-1] == 429
        assert bad.get("/v1/models", headers=visitor[1]).status_code == 401


def test_cors_is_opt_in(server, make_server):
    origin = {"Origin": "https://chat.example", "Access-Control-Request-Method": "POST"}
    closed = httpx.options(server.url + CHAT, headers=origin)
    assert "access-control-allow-origin" not in closed.headers
    s = make_server(CORS_ORIGINS="https://chat.example").start()
    allowed = httpx.options(s.url + CHAT, headers=origin)
    assert allowed.headers["access-control-allow-origin"] == "https://chat.example"
    evil = httpx.options(s.url + CHAT, headers={**origin, "Origin": "https://evil.example"})
    assert "access-control-allow-origin" not in evil.headers


@pytest.mark.parametrize("env", [{"ADMIN_API_KEY": "short"}, {"GATEWAY_SECRET": "short"}])
def test_weak_secrets_refuse_to_start(make_server, env):
    with pytest.raises(RuntimeError, match="at least 24 characters"):
        make_server(**env).start()


# --- limits, queue, cancel, timeout ------------------------------------------------------------------


def test_rate_limit(make_server):
    with make_server().start().client() as c:
        c.post("/api/config", json={"rate_limit_rpm": 3})
        replies = [c.post(CHAT, json={"messages": HELLO, "max_tokens": 1}) for _ in range(5)]
        assert [r.status_code for r in replies] == [200, 200, 200, 429, 429]
        assert int(replies[-1].headers["retry-after"]) > 0


LONG = {"messages": HELLO, "max_tokens": 32000, "stream": True}


@pytest.fixture
def endless(make_server):
    """A server whose model never stops by itself, with room for a long answer."""
    return make_server(DEFAULT_MODEL="test-fixture-endless", DEFAULT_N_CTX="32768").start()


def test_disconnect_stops_generation(endless):
    with endless.client() as c:
        with c.stream("POST", CHAT, json=LONG) as r:
            lines = r.iter_lines()
            for _ in range(20):
                next(lines)
            assert c.get("/api/status").json()["requests"]["active"] == 1
        assert wait_until(lambda: c.get("/api/status").json()["requests"]["active"] == 0, 2)
        assert wait_until(lambda: c.get("/api/status").json()["usage"]["recent"])
        last = c.get("/api/status").json()["usage"]["recent"][0]
        assert last["outcome"] == "cancelled" and last["completion_tokens"] < 31000


def test_queue_limit_and_order(endless):
    with endless.client() as c:
        c.post("/api/config", json={"max_queue": 1})
        results: list[int] = []

        def ask():
            body = {**LONG, "max_tokens": 6000}
            with endless.client() as other, other.stream("POST", CHAT, json=body) as r:
                r.read()
                results.append(r.status_code)

        def counts():
            requests = c.get("/api/status").json()["requests"]
            return requests["active"], requests["queued"]

        threads = [threading.Thread(target=ask) for _ in range(2)]
        for t in threads:
            t.start()
        assert wait_until(lambda: counts() == (1, 1))
        busy = c.post(CHAT, json=LONG)
        assert busy.status_code == 429 and busy.json()["error"]["code"] == "queue_full"
        for t in threads:
            t.join()
        assert results == [200, 200]


def test_request_timeout(endless):
    with endless.client() as c:
        c.post("/api/config", json={"request_timeout_s": 5})
        r = c.post(CHAT, json={**LONG, "stream": False})
        if r.status_code == 200:
            pytest.skip("this machine generated 32,000 tokens in under 5 seconds")
        assert r.status_code == 504 and r.json()["error"]["code"] == "timeout"
        assert c.post(CHAT, json={"messages": HELLO, "max_tokens": 3}).status_code == 200


# --- configuration, model loading, restart -------------------------------------------------------------


def test_config_validation_and_defaults(admin):
    before = admin.get("/api/config").json()
    assert admin.post("/api/config", json={"temperature": 5}).status_code == 400
    assert admin.post("/api/config", json={"no_such_field": 1}).status_code == 400
    assert admin.get("/api/config").json() == before
    r = admin.post("/api/config", json={"max_tokens": 4}).json()
    assert r["max_tokens"] == 4 and r["reloaded"] is False
    assert admin.post(CHAT, json={"messages": HELLO}).json()["usage"]["completion_tokens"] == 4
    admin.post("/api/config", json={"max_tokens": before["max_tokens"]})


def test_system_prompt_reaches_the_model(admin):
    def count(messages):
        body = {"messages": messages, "max_tokens": 1}
        return admin.post(CHAT, json=body).json()["usage"]["prompt_tokens"]

    base = count(HELLO)
    admin.post("/api/config", json={"system_prompt": "abcdefgh"})
    assert count(HELLO) == base + 8  # the fixture has one token per character
    assert count([{"role": "system", "content": "abc"}, *HELLO]) == base + 3  # the request wins
    admin.post("/api/config", json={"system_prompt": ""})


def test_model_switch_and_rollback(admin):
    r = admin.post("/api/config", json={"active_model": "test-fixture-endless", "n_ctx": 1024})
    assert r.json()["reloaded"] is True
    assert admin.get("/api/status").json()["model"]["n_ctx"] == 1024
    for bad in ({"active_model": "broken"}, {"active_model": "deepseek-r1-qwen-1.5b-abliterated"},
                {"n_ctx": 999_999}):
        r = admin.post("/api/config", json=bad)
        assert r.status_code == 409 and r.json()["error"]["code"] == "model_load_failed"
        model = admin.get("/api/status").json()["model"]
        assert model["state"] == "ready" and model["active"]["id"] == "test-fixture-endless"
    back = {"active_model": "test-fixture", "n_ctx": 4096}
    assert admin.post("/api/config", json=back).status_code == 200
    r = admin.post(CHAT, json={"messages": HELLO}).json()
    assert r["choices"][0]["message"]["content"] == ANSWER


def test_missing_model_keeps_the_dashboard_up(make_server):
    s = make_server(DEFAULT_MODEL="deepseek-r1-qwen-1.5b-abliterated").start()
    assert httpx.get(s.url + "/health").status_code == 503
    with s.client() as c:
        assert "not downloaded" in c.get("/api/status").json()["model"]["error"]
        assert c.post(CHAT, json={"messages": HELLO}).status_code == 503
        assert c.post("/api/config", json={"active_model": "test-fixture"}).status_code == 200
        assert c.post(CHAT, json={"messages": HELLO}).status_code == 200


def test_restart_keeps_state(make_server):
    s = make_server().start()
    with s.client() as c:
        key = c.post("/api/keys", json={"name": "Kept"}).json()["key"]
        c.post("/api/config", json={"temperature": 0.33, "n_ctx": 2048})
        cid = c.post("/api/conversations", json={"title": "Kept"}).json()["id"]
        c.post(f"/api/conversations/{cid}/messages", json={"role": "user", "content": "still here"})
        reply = c.post(CHAT, json={"messages": HELLO})
        assert reply.status_code == 200, reply.text
        assert wait_until(lambda: c.get("/api/status").json()["usage"]["all_time"]["requests"] == 1)
    assert s.stop() in (0, -15)
    s.start()
    with s.client() as c, s.client(key) as user:
        assert user.get("/api/me").json()["name"] == "Kept"
        assert c.get("/api/config").json()["temperature"] == 0.33
        status = c.get("/api/status").json()
        assert status["model"]["n_ctx"] == 2048 and status["usage"]["all_time"]["requests"] == 1
        assert c.get(f"/api/conversations/{cid}").json()["messages"][0]["content"] == "still here"
        assert c.post(CHAT, json={"messages": HELLO}).status_code == 200


def test_shutdown_during_generation(endless):
    """Ctrl+C or `docker stop` must not hang on a running answer."""
    with endless.client() as c, c.stream("POST", CHAT, json=LONG) as r:
        lines = r.iter_lines()
        next(lines)
        started = time.time()
        endless.process.terminate()
        try:
            for _ in lines:
                pass
        except httpx.TransportError:
            pass
    endless.process.wait(20)
    assert time.time() - started < 5
