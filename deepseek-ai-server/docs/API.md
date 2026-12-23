# API

Base URL: your server or gateway address. Every endpoint except `/health` needs `Authorization: Bearer <key>`.

Errors have OpenAI's shape: `{"error": {"message", "type", "param", "code"}}`.

## Chat: `POST /v1/chat/completions`

Works with OpenAI client libraries:

```python
from openai import OpenAI

client = OpenAI(base_url="https://YOUR-ADDRESS/v1", api_key="sk-ds-...")
stream = client.chat.completions.create(
    model="deepseek-r1-qwen-1.5b-abliterated",
    messages=[{"role": "user", "content": "Why is the sky blue?"}],
    stream=True,
)
for chunk in stream:
    if chunk.choices:
        print(chunk.choices[0].delta.content or "", end="", flush=True)
```

| Field | Notes |
|---|---|
| `messages` | Required. Roles `system`, `developer`, `user`, `assistant`. Text only |
| `model` | Optional. Must be the active model, otherwise 409 |
| `stream`, `stream_options.include_usage` | Server-sent events, ending with `data: [DONE]` |
| `temperature`, `top_p`, `max_tokens`, `max_completion_tokens`, `stop`, `seed`, `presence_penalty`, `frequency_penalty` | As in OpenAI's API. `max_tokens` includes the reasoning |
| `reasoning_effort` | `"none"` turns thinking off. Any other value turns it on; levels make no difference |
| `top_k`, `min_p`, `repeat_penalty` | llama.cpp samplers |
| `truncation` | `"auto"` drops the oldest messages when the context is full. By default you get a 400 |

Not supported, and refused with a 400: tools, images, JSON mode, `logprobs`, `n` above 1.

The reply adds `reasoning_content` (the model's thinking, also in stream deltas), `timings` and `dropped_messages`.

**Behind Cloudflare, use `stream: true`.** Cloudflare drops a response that stays silent for about 100 seconds, and a non-streaming answer is silent until it is complete.

## Other endpoints

| Endpoint | Key | Purpose |
|---|---|---|
| `GET /health` | none | `{"status", "model"}`. 503 if no model could be loaded |
| `GET /v1/models` | any | Installed models; `active` marks the loaded one |
| `GET /api/me` | any | Name and role of this key |
| `GET /api/status` | any | Model state and queue. Admins also get RAM, CPU, latency and token totals |
| `GET /api/config` | admin | Current configuration |
| `POST /api/config` | admin | Change some fields. Waits for a reload if one is needed; if loading fails, the old model stays |
| `GET /api/models` | admin | All verified and local models, with download progress |
| `POST /api/models/{id}/download` | admin | Start a download |
| `GET`, `POST /api/keys`; `DELETE /api/keys/{id}` | admin | Manage keys. A new key is shown once |
| `GET`, `POST /api/conversations` | any | List or create this key's chats |
| `GET`, `PATCH`, `DELETE /api/conversations/{id}` | any | Read, rename or delete one |
| `POST /api/conversations/{id}/messages` | any | Append a message |
| `DELETE /api/conversations/{id}/messages/{message_id}` | any | Delete this message and all after it |

Configuration fields: `active_model`, `n_ctx`, `n_threads`, `n_batch` (these four reload the model), `temperature`, `top_p`, `top_k`, `min_p`, `repeat_penalty`, `max_tokens`, `system_prompt`, `thinking`, `request_timeout_s`, `max_queue`, `rate_limit_rpm`.

## Error codes

| Status | Code | Meaning |
|---|---|---|
| 400 | `invalid_request`, `context_length_exceeded` | Fix the request |
| 401 | `invalid_api_key` | Missing, wrong or deleted key |
| 403 | `admin_required`, `gateway_required` | Not allowed with this key, or by this route |
| 409 | `model_not_active`, `model_load_failed` | |
| 413 | `request_too_large` | Over 2 MB |
| 429 | `rate_limit_exceeded`, `queue_full` | Wait for `Retry-After` seconds |
| 502 | `server_offline` | From the gateway: your machine or tunnel is off |
| 503 | `model_not_ready` | Still loading, or failed to load |
| 504 | `timeout` | Over `request_timeout_s` |
