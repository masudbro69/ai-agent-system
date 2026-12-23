# DeepSeek AI server

A private chat server that runs a small DeepSeek R1 model on an ordinary CPU, with a web app, an admin dashboard and an OpenAI-compatible API.

```
Browser or app ──► Cloudflare Worker ──► Cloudflare Tunnel ──► this server (FastAPI + llama.cpp)
                   web page, first checks   private link           keys, limits, chats, the model
```

The model runs only on your machine. Cloudflare never runs it, and your machine has no open port.

## Know before you start

- **It is online only while your machine is on.** No free host checked runs this model around the clock without a payment card. [The comparison](deployment/README.md) lists the options.
- **It is a small model.** The default has 1.5 billion parameters. It handles short questions and simple code, and it makes mistakes.
- **"Uncensored" is the publisher's claim.** It means fewer refusals, not better answers. [Details and licenses](models/README.md).
- **It is not version 1214.** That model needs over 100 GB of memory. [Details](models/README.md#about-version-1214).
- **One answer at a time.** Others wait in a short queue.

You need 3 GB of free RAM, 4 GB of disk, and a CPU with AVX2 (most since 2015).

## Set it up in 10 steps

### 1. Get the code on GitHub

Fork or push this repository to your account, then:

```bash
git clone https://github.com/YOUR-NAME/YOUR-REPOSITORY.git
cd YOUR-REPOSITORY/deepseek-ai-server
```

### 2. Create your settings

```bash
cp .env.example .env
python3 -c "import secrets; print('ADMIN_API_KEY=sk-admin-' + secrets.token_urlsafe(32)); print('GATEWAY_SECRET=' + secrets.token_urlsafe(32))"
```

Paste both lines into `.env`, replacing the empty ones. Leave `GATEWAY_SECRET` empty until step 7 if you want to try the server locally first. Never commit `.env`.

### 3. Choose the model and its size

The default is right for 4 to 8 GB of RAM. To change it, set `DEFAULT_MODEL` and `DEFAULT_N_CTX` in `.env`. All listed models use Q4_K_M quantization, a good balance of size and quality. Doubling the context length of the default model from 4,096 adds about 0.12 GB.

### 4. Install and start

**A. With Docker** (easiest, also on Windows and macOS). It builds llama.cpp and downloads the model the first time.

```bash
docker compose up -d --build
docker compose logs -f server
```

**B. With Python 3.11 or newer** on Linux or macOS, with a C++ compiler:

```bash
python3 -m venv .venv && . .venv/bin/activate
pip install -r backend/requirements.txt    # compiles llama.cpp, about 5 minutes
python -m backend.download_model           # 1.1 GB, checked
python -m backend
```

### 5. Test it on your machine

Open <http://localhost:8000>, sign in with `ADMIN_API_KEY` and ask something. If you set `GATEWAY_SECRET`, sign-in works only through Cloudflare, so do this with it empty.

```bash
curl http://localhost:8000/health
curl http://localhost:8000/v1/chat/completions \
  -H "Authorization: Bearer YOUR_KEY" -H "Content-Type: application/json" \
  -d '{"messages":[{"role":"user","content":"What is 17 + 25?"}]}'
```

### 6. Create the Cloudflare Tunnel

This needs a free Cloudflare account, but no domain and no card.

1. In the Cloudflare dashboard, open **Workers VPC**, then **Tunnels**, and create a tunnel. Copy its token and its ID.
2. With Docker, put the token in `.env` as `TUNNEL_TOKEN`, then run `docker compose --profile tunnel up -d`.
   Without Docker, run the `cloudflared` install command that the dashboard shows.

### 7. Connect the gateway

Make sure `GATEWAY_SECRET` is set in `.env` and the server was restarted after that. Then:

```bash
cd deployment/cloudflare-worker
npm install
npx wrangler login
npx wrangler vpc service create deepseek --type http --tunnel-id YOUR_TUNNEL_ID --hostname server --http-port 8000
```

Use `--hostname localhost` if you did not use Docker. Paste the ID it prints into `wrangler.jsonc`.

### 8. Set the secret and publish

```bash
npx wrangler deploy
npx wrangler secret put GATEWAY_SECRET     # the same value as in .env
```

Wrangler prints your public address: `https://deepseek-gateway.YOUR-NAME.workers.dev`.

### 9. Test through the public address

```bash
curl https://YOUR-ADDRESS/health
curl -N https://YOUR-ADDRESS/v1/chat/completions \
  -H "Authorization: Bearer YOUR_KEY" -H "Content-Type: application/json" \
  -d '{"stream":true,"messages":[{"role":"user","content":"Say hello."}]}'
```

The words should arrive one by one.

### 10. Check access from outside, then share

Open the address on your phone with Wi-Fi off. In the dashboard, create a separate key for each person or app. Do not share the admin key.

## Everyday use

| Task | How |
|---|---|
| Change temperature, prompt, limits, model | Dashboard, the gauge icon next to your name |
| Update | `git pull && docker compose up -d --build` |
| Back up chats and keys | Stop the server, then copy the `data` folder or volume |
| Lost admin key | Put a new one in `.env` and restart |

**If something fails:**

| You see | Do this |
|---|---|
| "Not enough memory" | Lower the context length or choose a smaller model |
| "The AI server is offline" | Start the server and check that the tunnel shows as connected |
| "Direct access is disabled" | Use the Worker's address, or clear `GATEWAY_SECRET` |
| "Illegal instruction" at start | The CPU lacks AVX2. Use install method B, which compiles for your CPU |

## Security

- Secrets come from the environment only. The admin key must have at least 24 characters or the server refuses to start.
- Issued keys are stored as SHA-256 hashes and shown once. Each key sees only its own chats.
- With `GATEWAY_SECRET` set, requests that bypass your Worker are refused.
- Limits apply per key, and failed sign-ins per visitor. Request size, time and queue length are capped.
- Model output is untrusted: the page cleans it, blocks remote images, and allows no inline scripts.
- Anyone with your admin key, or with access to the machine, can read every stored chat.

## Development

```bash
pip install -r tests/requirements.txt
pytest                                    # real llama.cpp with a tiny test model, about 40 seconds
REAL_MODEL_DIR=models pytest tests/test_real_model.py -s     # with the downloaded DeepSeek model
```

`tests/make_test_model.py` builds a 3 MB GGUF that recites one fixed reply. It is a test tool, not a language model, and the server never uses it by itself.

| Path | Contents |
|---|---|
| `backend/` | API, inference queue, model manager, authentication, database |
| `frontend/` | Web app in plain JavaScript, no build step |
| `models/` | Model notes and downloaded files |
| `deployment/` | Cloudflare Worker, hosting comparison, CI workflow |
| `docs/API.md` | API reference |
| `tests/` | Automated tests |
