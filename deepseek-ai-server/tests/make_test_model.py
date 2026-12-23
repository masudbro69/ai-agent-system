"""Build a tiny GGUF with hand-set weights that always recites one known reply.

This is a TEST FIXTURE, not a language model: it cannot answer anything. It exists so the tests can
run the real llama.cpp code path (GGUF loader, BPE tokenizer, KV cache, sampler, chat template) and
check the exact text that comes out, without a 1.1 GB download.

How it works: attention and feed-forward outputs are zero, so the last token's embedding reaches the
output layer unchanged. The output layer maps each token's embedding to the token that should follow.
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

import gguf
import numpy as np

BOS, EOS, USER, ASSISTANT = "<｜begin▁of▁sentence｜>", "<｜end▁of▁sentence｜>", "<｜User｜>", "<｜Assistant｜>"
NEWLINE, BLANK = "\u010a", "\u010a\u010a"  # "\n" and "\n\n" in GPT-2's byte alphabet

REASONING = "The user sent a message. This fixture has one fixed reply, so I will recite it."
ANSWER = """## Test fixture reply

This text comes from a **tiny hand-built GGUF**, not from DeepSeek. It proves that loading, tokenizing, sampling and streaming all work.

```python
def greet(name: str) -> str:
    return f"Hello, {name}!"
```

- Unicode survives token boundaries: বাংলা, 你好, 🚀
- Install a real model to get real answers.
"""

TEMPLATE = (
    "{% set ns = namespace(s='') %}{% for m in messages %}{% if m['role'] == 'system' %}"
    "{% set ns.s = m['content'] %}{% endif %}{% endfor %}{{ bos_token }}{{ ns.s }}"
    "{% for m in messages %}{% if m['role'] == 'user' %}{{ '<｜User｜>' + m['content'] }}{% endif %}"
    "{% if m['role'] == 'assistant' %}{{ '<｜Assistant｜>' + m['content'].split('</think>')[-1] "
    "+ '<｜end▁of▁sentence｜>' }}{% endif %}{% endfor %}"
    "{% if add_generation_prompt %}{{ '<｜Assistant｜><think>\\n' }}{% endif %}"
)


def byte_alphabet() -> dict[int, str]:
    """GPT-2's reversible byte-to-printable-character table."""
    printable = [*range(33, 127), *range(161, 173), *range(174, 256)]
    table = {b: chr(b) for b in printable}
    for n, b in enumerate(b for b in range(256) if b not in table):
        table[b] = chr(256 + n)
    return table


def split_unique(text: str, taken: set[str]) -> list[str]:
    """Cut text into tokens that never repeat, some of them in the middle of a UTF-8 character."""
    alphabet = byte_alphabet()
    pieces: list[str] = []
    for word in re.findall(r"\s*\S+|\s+$", text):
        encoded = "".join(alphabet[b] for b in word.encode())
        half = len(encoded) // 2
        pieces += [encoded] if word.isascii() else [encoded[:half], encoded[half:]]
    out, pending = [], ""
    for piece in pieces:
        pending += piece
        if pending not in taken:
            taken.add(pending)
            out.append(pending)
            pending = ""
    if pending:
        out[-1] += pending
    return out


def build(path: Path, *, endless: bool = False, context: int = 32768) -> Path:
    vocab = list(byte_alphabet().values()) + [BLANK]
    kinds = [gguf.TokenType.NORMAL] * len(vocab)
    for special in (BOS, EOS, USER, ASSISTANT):
        vocab.append(special)
        kinds.append(gguf.TokenType.CONTROL)
    for tag in ("<think>", "</think>"):
        vocab.append(tag)
        kinds.append(gguf.TokenType.USER_DEFINED)

    taken = set(vocab)
    reasoning, answer = split_unique(REASONING, taken), split_unique(ANSWER, taken)
    vocab += reasoning + answer
    kinds += [gguf.TokenType.NORMAL] * (len(reasoning) + len(answer))
    index = {token: i for i, token in enumerate(vocab)}

    chain = [NEWLINE, *reasoning, "</think>", BLANK, *answer]
    follows = dict(zip(chain, chain[1:], strict=False))
    follows[answer[-1]] = answer[0] if endless else EOS

    size, heads, layers, ff = 256, 4, 2, 64
    rng = np.random.default_rng(7)
    embeddings = rng.choice([-1.0, 1.0], size=(len(vocab), size)).astype(np.float32)
    output = np.zeros_like(embeddings)
    for token, successor in follows.items():
        output[index[successor]] += embeddings[index[token]] * (60 / size)

    w = gguf.GGUFWriter(path, "qwen2")
    w.add_name("test-fixture")
    w.add_context_length(context)
    w.add_embedding_length(size)
    w.add_block_count(layers)
    w.add_feed_forward_length(ff)
    w.add_head_count(heads)
    w.add_head_count_kv(heads)
    w.add_layer_norm_rms_eps(1e-6)
    w.add_rope_freq_base(10000.0)
    w.add_tokenizer_model("gpt2")
    w.add_tokenizer_pre("deepseek-r1-qwen")
    w.add_token_list(vocab)
    w.add_token_types(kinds)
    w.add_token_merges([f"{NEWLINE} {NEWLINE}"])
    w.add_bos_token_id(index[BOS])
    w.add_eos_token_id(index[EOS])
    w.add_chat_template(TEMPLATE)

    ones, zeros = np.ones(size, np.float32), np.zeros(size, np.float32)
    noise = rng.normal(0, 0.02, (size, size)).astype(np.float32)
    w.add_tensor("token_embd.weight", embeddings)
    w.add_tensor("output_norm.weight", ones)
    w.add_tensor("output.weight", output)
    for n in range(layers):
        block = f"blk.{n}"
        w.add_tensor(f"{block}.attn_norm.weight", ones)
        w.add_tensor(f"{block}.ffn_norm.weight", ones)
        for part in ("q", "k", "v"):
            w.add_tensor(f"{block}.attn_{part}.weight", noise)
            w.add_tensor(f"{block}.attn_{part}.bias", zeros)
        w.add_tensor(f"{block}.attn_output.weight", np.zeros((size, size), np.float32))
        w.add_tensor(f"{block}.ffn_gate.weight", noise[:ff])
        w.add_tensor(f"{block}.ffn_up.weight", noise[:ff])
        w.add_tensor(f"{block}.ffn_down.weight", np.zeros((size, ff), np.float32))
    w.write_header_to_file()
    w.write_kv_data_to_file()
    w.write_tensors_to_file()
    w.close()
    return path


if __name__ == "__main__":
    target = Path(sys.argv[1])
    target.mkdir(parents=True, exist_ok=True)
    print(build(target / "test-fixture.gguf"))
    print(build(target / "test-fixture-endless.gguf", endless=True))
