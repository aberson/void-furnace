#!/usr/bin/env python3
"""THROWAWAY probe: does ollama emit Qwen3-Coder-30B-A3B tool calls as
STRUCTURED ``message.tool_calls`` or leak them as TEXT in ``message.content``?

Context: Phase OSS wants an open-weight agentic coder for the zero-OAuth
loop. ``qwen2.5-coder:7b`` leaks tool calls as raw-JSON text (the Step-15
recovery in ``models/ollama_agentic.py`` rescues it). Qwen3-Coder is a
2025 agentic-trained MoE whose NATIVE tool-call format is XML-wrapped
``<tool_call>{...}</tool_call>`` -- which the current recovery (it only
parses content that BEGINS with raw JSON ``{``/``[``) would NOT catch.
This probe runs the real agentic loop against the model and reports, per
turn, whether ollama normalized the call into structured ``tool_calls``
or left it as text -- and if text, whether the current recovery fires.

stdlib only (urllib/json/subprocess/tempfile/pathlib). NO deps, NO
void_furnace import (so it runs under WSL system python3 against the live
ollama on localhost). Run in WSL:

    python3 /mnt/c/Users/abero/dev/void_furnace/scripts/spikes/qwen3coder_probe.py

Delete after the findings land in
documentation/investigations/open-model-improvements/.
"""

from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

OLLAMA_URL = "http://127.0.0.1:11434/api/chat"
MODEL = "hf.co/unsloth/Qwen3-Coder-30B-A3B-Instruct-GGUF:UD-Q3_K_XL"
MAX_ITERS = 8
HTTP_TIMEOUT_S = 600
BASH_TIMEOUT_S = 60

TOOLS: list[dict[str, Any]] = [
    {
        "type": "function",
        "function": {
            "name": "write_file",
            "description": (
                "Write text content to a file at the given path (relative to "
                "the working directory). Creates or overwrites the file."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "relative file path"},
                    "content": {"type": "string", "description": "full file content"},
                },
                "required": ["path", "content"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "run_bash",
            "description": (
                "Run a shell command in the working directory and return its "
                "stdout, stderr, and exit code."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "cmd": {"type": "string", "description": "shell command to run"},
                },
                "required": ["cmd"],
            },
        },
    },
]

SYSTEM_PROMPT = (
    "You are a coding agent. You have two tools: write_file(path, content) and "
    "run_bash(cmd). Use them to complete the task. Work step by step: call one "
    "tool at a time and read each tool result before deciding the next call. "
    "When the task is fully done, reply with a short plain-text summary and DO "
    "NOT call any more tools."
)

# Pytest-free task so any system python3 verifies it (no dep on a venv).
TASK_PROMPT = (
    "In the current working directory, do the following:\n"
    "1. Use write_file to create calc.py containing exactly:\n"
    "       def add(a, b):\n"
    "           return a + b\n"
    "2. Use write_file to create check.py that imports add from calc and "
    "prints add(2, 3).\n"
    "3. Use run_bash to run: python3 check.py\n"
    "4. Confirm it printed 5, then report done."
)


# --- current Step-15 recovery logic (copied verbatim for an in-probe check) ---
_KNOWN_TOOL_NAMES = frozenset({"write_file", "run_bash"})


def _strip_leading_code_fence(text: str) -> str:
    s = text.lstrip()
    if s.startswith("```"):
        newline = s.find("\n")
        if newline != -1:
            return s[newline + 1 :]
    return s


def _normalize_text_tool_call(obj: Any) -> dict[str, Any] | None:
    if not isinstance(obj, dict):
        return None
    fn = obj.get("function")
    src = fn if isinstance(fn, dict) else obj
    name = src.get("name")
    if not (isinstance(name, str) and name in _KNOWN_TOOL_NAMES):
        return None
    args = src.get("arguments")
    if args is None:
        args = src.get("parameters", {})
    return {"function": {"name": name, "arguments": args}}


def current_recovery_catches(content: str) -> list[dict[str, Any]]:
    """Mirror of ollama_agentic._extract_tool_calls_from_content (Step 15)."""
    body = _strip_leading_code_fence(content).lstrip()
    if not body or body[0] not in "{[":
        return []
    try:
        value, _end = json.JSONDecoder().raw_decode(body)
    except (json.JSONDecodeError, RecursionError):
        return []
    candidates = value if isinstance(value, list) else [value]
    calls = []
    for cand in candidates:
        norm = _normalize_text_tool_call(cand)
        if norm is not None:
            calls.append(norm)
    return calls


# --- tools ---------------------------------------------------------------


def tool_write_file(scratch: Path, args: dict[str, Any]) -> str:
    rel = str(args.get("path", "")).strip()
    content = args.get("content", "")
    if not isinstance(content, str):
        content = json.dumps(content)
    if not rel:
        return "ERROR: write_file called with empty path"
    target = (scratch / rel).resolve()
    try:
        target.relative_to(scratch.resolve())
    except ValueError:
        return f"ERROR: refused to write outside scratch dir: {rel!r}"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(content, encoding="utf-8")
    return f"OK: wrote {len(content)} bytes to {rel}"


def tool_run_bash(scratch: Path, args: dict[str, Any]) -> str:
    cmd = str(args.get("cmd", "")).strip()
    if not cmd:
        return "ERROR: run_bash called with empty cmd"
    try:
        proc = subprocess.run(
            cmd,
            shell=True,
            cwd=str(scratch),
            capture_output=True,
            text=True,
            timeout=BASH_TIMEOUT_S,
        )
    except subprocess.TimeoutExpired:
        return f"ERROR: command timed out after {BASH_TIMEOUT_S}s"
    return (
        f"exit_code={proc.returncode}\n--- stdout ---\n{proc.stdout[:2000]}\n"
        f"--- stderr ---\n{proc.stderr[:2000]}"
    )


def dispatch_tool(scratch: Path, name: str, args: dict[str, Any]) -> str:
    if name == "write_file":
        return tool_write_file(scratch, args)
    if name == "run_bash":
        return tool_run_bash(scratch, args)
    return f"ERROR: unknown tool {name!r}"


def chat(messages: list[dict[str, Any]]) -> tuple[dict[str, Any], float, int, int]:
    payload = {
        "model": MODEL,
        "stream": False,
        "messages": messages,
        "tools": TOOLS,
        "options": {"temperature": 0.0},
    }
    req = urllib.request.Request(
        OLLAMA_URL,
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
    )
    t0 = time.time()
    with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT_S) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    dt = time.time() - t0
    msg = data.get("message", {})
    return msg, dt, data.get("prompt_eval_count", 0) or 0, data.get("eval_count", 0) or 0


def banner(label: str) -> None:
    print(f"\n{'=' * 72}\n{label}\n{'=' * 72}", flush=True)


def main() -> int:
    banner(f"QWEN3-CODER PROBE: {MODEL}")
    messages: list[dict[str, Any]] = [
        {"role": "system", "content": SYSTEM_PROMPT},
        {"role": "user", "content": TASK_PROMPT},
    ]
    total_in = total_out = 0
    structured_turns = 0
    text_leak_turns = 0
    recovery_would_fire = 0
    with tempfile.TemporaryDirectory(prefix="qwen3probe_") as td:
        scratch = Path(td)
        print(f"scratch={scratch}", flush=True)
        for i in range(1, MAX_ITERS + 1):
            banner(f"ITERATION {i}: model turn")
            try:
                msg, dt, tin, tout = chat(messages)
            except (urllib.error.URLError, TimeoutError) as exc:
                print(f"HTTP ERROR: {exc!r}", flush=True)
                break
            total_in += tin
            total_out += tout
            content = msg.get("content", "") or ""
            tool_calls = msg.get("tool_calls") or []
            toks_per_s = (tout / dt) if dt else 0.0
            print(
                f"latency={dt:.1f}s  out_tokens={tout}  ~{toks_per_s:.1f} tok/s  "
                f"structured_tool_calls={len(tool_calls)}",
                flush=True,
            )
            if content:
                print(f"--- model_content (first 1500) ---\n{content[:1500]}", flush=True)

            if tool_calls:
                structured_turns += 1
            elif content.strip():
                # No structured calls but the model said something -- is it a
                # leaked tool call (text) or a genuine 'done' summary?
                rec = current_recovery_catches(content)
                if rec:
                    recovery_would_fire += 1
                    print(f">> current Step-15 recovery WOULD fire ({len(rec)} call)", flush=True)
                else:
                    has_xml = "<tool_call>" in content or "<tool_call" in content
                    looks_like_call = any(t in content for t in ("write_file", "run_bash"))
                    if has_xml or looks_like_call:
                        text_leak_turns += 1
                        fmt = "<tool_call> XML" if has_xml else "other text form"
                        print(
                            f">> TEXT-LEAKED tool call in {fmt}; current recovery "
                            f"does NOT catch it -> adapter needs a parser for this",
                            flush=True,
                        )

            messages.append(msg)
            if not tool_calls:
                print("(no structured tool calls -> loop would stop here)", flush=True)
                break
            for tc in tool_calls:
                fn = tc.get("function", {})
                name = fn.get("name", "")
                raw = fn.get("arguments", {})
                args = (
                    raw
                    if isinstance(raw, dict)
                    else (json.loads(raw) if isinstance(raw, str) else {})
                )
                print(f"-> TOOL CALL: {name}", flush=True)
                result = dispatch_tool(scratch, name, args)
                print(f"<- {result[:600]}", flush=True)
                messages.append({"role": "tool", "content": result})

        calc_py = scratch / "calc.py"
        calc_ok = calc_py.exists()
        verify_ok = False
        if calc_ok:
            v = subprocess.run(
                [
                    sys.executable,
                    "-c",
                    "import sys; sys.path.insert(0,'.'); "
                    "from calc import add; print(add(2,3)); "
                    "assert add(2,3)==5",
                ],
                cwd=str(scratch),
                capture_output=True,
                text=True,
            )
            verify_ok = v.returncode == 0
            print(
                f"\nindependent verify exit={v.returncode} stdout={v.stdout.strip()!r}", flush=True
            )

    banner("VERDICT")
    print(f"structured_tool_call_turns = {structured_turns}", flush=True)
    print(f"text_leak_turns (uncaught)  = {text_leak_turns}", flush=True)
    print(f"recovery_would_fire_turns   = {recovery_would_fire}", flush=True)
    print(f"calc.py_written             = {calc_ok}", flush=True)
    print(f"task_verified               = {verify_ok}", flush=True)
    print(f"total tokens in/out         = {total_in}/{total_out}", flush=True)
    if structured_turns and not text_leak_turns:
        print(
            "\n==> CLEAN: ollama returns Qwen3-Coder calls as STRUCTURED. Adapter works as-is.",
            flush=True,
        )
    elif recovery_would_fire and not text_leak_turns:
        print(
            "\n==> Text form, but the existing Step-15 recovery catches it. Adapter works as-is.",
            flush=True,
        )
    elif text_leak_turns:
        print(
            "\n==> Tool calls leak as text the recovery MISSES. Adapter needs a new parser.",
            flush=True,
        )
    else:
        print(
            "\n==> Inconclusive (model emitted no tool calls). Check the transcript above.",
            flush=True,
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
