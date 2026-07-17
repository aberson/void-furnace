#!/usr/bin/env python3
"""THROWAWAY: clean warm prefill+decode measurement for Qwen3-Coder probe.

Run twice (first call warms the model, second is the clean measurement):
    python3 scripts/spikes/qwen3coder_speed.py
Delete with qwen3coder_probe.py once findings land.
"""

import json
import time
import urllib.request

MODEL = "hf.co/unsloth/Qwen3-Coder-30B-A3B-Instruct-GGUF:UD-Q3_K_XL"
URL = "http://127.0.0.1:11434/api/chat"

# ~900-token input: a long refactor prompt so prefill token count is meaningful.
filler = " ".join(
    f"def func_{i}(a, b): return a + b  # helper {i} used across the codebase" for i in range(80)
)
PROMPT = (
    "Refactor the following module for clarity, add type hints and docstrings. "
    "Output only the refactored code.\n\n" + filler
)


def call() -> dict:
    payload = {
        "model": MODEL,
        "stream": False,
        "messages": [{"role": "user", "content": PROMPT}],
        "options": {"temperature": 0, "num_ctx": 16384},
    }
    req = urllib.request.Request(
        URL, data=json.dumps(payload).encode(), headers={"Content-Type": "application/json"}
    )
    t0 = time.time()
    with urllib.request.urlopen(req, timeout=600) as r:
        d = json.loads(r.read().decode())
    d["_wall"] = time.time() - t0
    return d


def report(tag: str, d: dict) -> None:
    pc = d.get("prompt_eval_count", 0)
    pd = d.get("prompt_eval_duration", 1) / 1e9
    ec = d.get("eval_count", 0)
    ed = d.get("eval_duration", 1) / 1e9
    ld = d.get("load_duration", 0) / 1e9
    print(f"[{tag}] load={ld:.1f}s wall={d['_wall']:.1f}s")
    print(f"[{tag}] prefill: {pc} tok / {pd:.2f}s = {pc / pd:.1f} tok/s")
    print(f"[{tag}] decode:  {ec} tok / {ed:.1f}s = {ec / ed:.1f} tok/s")


print("warming...")
report("warm-up", call())
print("\nclean measurement (model resident):")
report("clean", call())
