# Hosting: what is really free

Limits checked in December 2026. They change often, so check again before you rely on them.

**No service checked offers free, always-on hosting for this model without a payment card.** The free route that lasts is your own computer behind a free Cloudflare gateway. That is what the main README sets up.

| Host | Runs the model? | Card? | Verdict |
|---|---|---|---|
| **Your own PC + Cloudflare** | Yes | No | **Recommended.** Online while the PC is on |
| Cloudflare Workers | No: 128 MB of memory, 10 ms CPU per request | No | Used only as the gateway and for the web page |
| Oracle Cloud Always Free (ARM, 12 GB) | Yes | Usually | Best always-on choice if you accept a card check. Idle machines can be reclaimed, and capacity is often unavailable |
| Hugging Face Docker Space | Yes, 16 GB RAM | PRO, $9 a month | Creating one now needs PRO. The disk is wiped on restart |
| Hugging Face ZeroGPU | Only through Gradio and PyTorch | No | About 2 to 5 minutes of GPU a day. Not this server |
| GitHub Codespaces | Yes, for a demo | No | 60 hours a month on 2 cores; stops when idle |
| Google Colab | Temporary only | No | Its rules forbid running unrelated web services |
| Kaggle | Temporary only | No | Notebook sessions end, so not a server. Current limits were not verified |
| GitHub | No | No | Source code and automated tests |

## Simpler alternative: Tailscale Funnel

No Worker and no domain, but the free plan is for personal use and your server is exposed directly. With the server running and Tailscale installed:

```bash
tailscale funnel 8000
```

It prints a public `https://….ts.net` address. Leave `GATEWAY_SECRET` empty for this route.

Do not use Cloudflare's account-free "quick tunnels" (`trycloudflare.com`): they do not support streaming.

## Oracle Cloud, or any Linux server

Follow steps 2 to 6 of the main README on that machine. The Docker image builds on ARM as well as on x86.

## Quick demo in GitHub Codespaces

Open a codespace on the repository, then run step 4B of the main README. Make port 8000 public in the **Ports** tab. The address stops working when the codespace stops.

## Automated tests on GitHub

`github-actions.yml` runs all tests, then downloads the real DeepSeek model and checks its answers. To turn it on, copy it in one commit:

```bash
mkdir -p ../.github/workflows
cp deployment/github-actions.yml ../.github/workflows/deepseek-ai-server.yml
```
