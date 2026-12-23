# Models

`.gguf` files go in this folder. They are too large for Git and are ignored by it.

```bash
python -m backend.download_model --list      # what is available
python -m backend.download_model             # the default, 1.1 GB
python -m backend.download_model MODEL_ID    # another one
```

Every download is pinned to an exact revision and checked against its SHA-256. An interrupted download continues where it stopped. You can also download from the dashboard.

## Verified models

Checked on Hugging Face on 2026-12-23. All are Q4_K_M files, and none needs a Hugging Face account.

| ID | File | RAM to plan for | License |
|---|---|---|---|
| `deepseek-r1-qwen-1.5b-abliterated` (default) | 1.1 GB | 3 GB | MIT (upstream) |
| `deepseek-r1-qwen-7b-abliterated` | 4.7 GB | 8 GB | MIT (upstream) |
| `deepseek-r1-llama-8b-abliterated` | 4.9 GB | 8 GB | Llama 3.1 Community License |
| `deepseek-v4.1-flash-1017-qwen-9b-abliterated` | 5.8 GB | 9 GB | Apache-2.0 (upstream) |

**License caution.** The licenses above belong to the models these were built from. The modified repositories themselves declare no license. Check this yourself before any commercial use.

## What "uncensored" means here

"Abliteration" removes the part of a model that produces refusals. It adds no knowledge, and it can make answers slightly worse.

| Model | What its publisher says |
|---|---|
| R1 Qwen 1.5B | "This is an uncensored version of deepseek-ai/DeepSeek-R1-Distill-Qwen-1.5B" |
| R1 Qwen 7B v2 | Uncensored, "a crude, proof-of-concept implementation" |
| R1 Llama 8B | Nothing: the model card is empty. The server therefore does **not** label it uncensored |
| V4.1 Flash 1017 Qwen 9B | 5 refusals in 100 test prompts, down from 99 in 100 |

This project has not tested these claims. The models may still refuse, and they may write harmful or false things. You are responsible for what you publish with them.

## About version "1214"

`deepseek-ai/DeepSeek-V4.1-Flash-1214` is real, but it is a very large mixture-of-experts model. The smallest uncensored GGUF found needs about 114 GB of memory, and its own card calls that version poor quality. No free host can run it. No small distilled version of 1214 was found.

The closest small relative is the 9B model above, distilled from the earlier **1017** release. It is not 1214.

## Using another GGUF

Copy the file into this folder and it appears in the dashboard, marked as unverified. The server uses the chat template stored in the file. To add it to the verified list, add an entry to `backend/models.json`; `chat_template` there can be `auto`, `deepseek-r1` or `chatml`.
