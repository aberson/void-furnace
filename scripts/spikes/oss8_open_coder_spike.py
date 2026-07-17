#!/usr/bin/env python3
"""Phase OSS Step 8 (OSS8) SPIKE -- THROWAWAY agentic-coder prototype.

This script is a throwaway research spike for Phase OSS Step 8. It is NOT
imported by the ``void_furnace`` package, NOT part of the test suite, and
carries NO production weight. Its only job: prove (or disprove) that a
minimal hand-rolled tool-use loop on a LOCAL open-weight model can make a
real file edit AND run a test on a trivial calc task. The captured output
feeds ``documentation/investigations/open-source-coder-spike.md``; once
the findings doc is written this file can be deleted.

What it does:
  - Drives ``qwen2.5:7b-instruct-q4_K_M`` served by ollama at
    http://127.0.0.1:11434 via the ``/api/chat`` function-calling API.
  - Exposes two tools to the model: ``write_file(path, content)`` and
    ``run_bash(cmd)``.
  - Runs an agentic loop: POST /api/chat (stream=false, temperature 0.0)
    with the running message list + the tools; if the response message has
    ``tool_calls``, execute each, append a ``{"role":"tool", ...}`` result
    message, and loop; stop when the model returns no tool_calls or a
    max-iteration cap (8) is hit.
  - Operates inside a fresh tempfile scratch dir so it NEVER writes into
    the repo tree. All ``write_file`` / ``run_bash`` paths are confined to
    that sandbox.
  - The trivial task: create ``calc.py`` with ``def add(a, b): return
    a + b``, then create ``test_calc.py`` asserting ``add(2, 3) == 5`` and
    run it with pytest via ``run_bash``, reporting the result.
  - Prints the FULL transcript (each model turn, each tool call, each tool
    result, the final pytest exit) to stdout so it can be pasted into the
    findings doc.

stdlib only: ``urllib.request``, ``json``, ``subprocess``, ``tempfile``,
``pathlib`` (+ ``sys``/``time`` for plumbing). NO new dependencies.

Run:
    uv run python scripts/spikes/oss8_open_coder_spike.py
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
MODEL = "qwen2.5:7b-instruct-q4_K_M"
MAX_ITERS = 8
HTTP_TIMEOUT_S = 300
BASH_TIMEOUT_S = 60

# Tool schemas advertised to the model on every /api/chat call.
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
    "When the task is fully done and the test has passed, reply with a short "
    "plain-text summary and DO NOT call any more tools."
)

TASK_PROMPT = (
    "In the current working directory, do the following:\n"
    "1. Use write_file to create calc.py containing exactly:\n"
    "       def add(a, b):\n"
    "           return a + b\n"
    "2. Use write_file to create test_calc.py that imports add from calc and "
    "asserts that add(2, 3) == 5. Write it as a pytest test function "
    "(def test_add(): assert add(2, 3) == 5).\n"
    "3. Use run_bash to run the test with: python -m pytest -q test_calc.py\n"
    "4. Report whether the test passed."
)


# --- transcript helpers -------------------------------------------------


def banner(label: str) -> None:
    print(f"\n{'=' * 72}\n{label}\n{'=' * 72}", flush=True)


def trunc(text: str, limit: int = 2000) -> str:
    if len(text) <= limit:
        return text
    return text[:limit] + f"\n... [truncated {len(text) - limit} chars]"


# --- tool implementations -----------------------------------------------


def tool_write_file(scratch: Path, args: dict[str, Any]) -> str:
    """Execute write_file confined to the scratch dir. Returns a result string."""
    rel = str(args.get("path", "")).strip()
    content = args.get("content", "")
    if not isinstance(content, str):
        content = json.dumps(content)
    if not rel:
        return "ERROR: write_file called with empty path"
    # Confine to scratch: resolve and verify it stays inside.
    target = (scratch / rel).resolve()
    try:
        target.relative_to(scratch.resolve())
    except ValueError:
        return f"ERROR: refused to write outside scratch dir: {rel!r}"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(content, encoding="utf-8")
    return f"OK: wrote {len(content)} bytes to {rel}"


def tool_run_bash(scratch: Path, args: dict[str, Any]) -> str:
    """Execute run_bash inside the scratch dir. Returns a result string."""
    cmd = str(args.get("cmd", "")).strip()
    if not cmd:
        return "ERROR: run_bash called with empty cmd"
    # Use the same interpreter that launched the spike so pytest resolves
    # in this uv-managed env regardless of the model's literal "python".
    cmd = cmd.replace("python -m pytest", f'"{sys.executable}" -m pytest')
    cmd = cmd.replace("python3 -m pytest", f'"{sys.executable}" -m pytest')
    try:
        proc = subprocess.run(
            cmd,
            shell=True,  # spike-only: the model emits shell strings
            cwd=str(scratch),
            capture_output=True,
            text=True,
            timeout=BASH_TIMEOUT_S,
        )
    except subprocess.TimeoutExpired:
        return f"ERROR: command timed out after {BASH_TIMEOUT_S}s"
    return (
        f"exit_code={proc.returncode}\n"
        f"--- stdout ---\n{trunc(proc.stdout)}\n"
        f"--- stderr ---\n{trunc(proc.stderr)}"
    )


def dispatch_tool(scratch: Path, name: str, args: dict[str, Any]) -> str:
    if name == "write_file":
        return tool_write_file(scratch, args)
    if name == "run_bash":
        return tool_run_bash(scratch, args)
    return f"ERROR: unknown tool {name!r}"


# --- ollama chat --------------------------------------------------------


def chat(messages: list[dict[str, Any]]) -> tuple[dict[str, Any], float]:
    """POST one /api/chat turn. Returns (message, latency_s)."""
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
    msg: dict[str, Any] = data.get("message", {})
    return msg, dt


# --- agentic loop -------------------------------------------------------


def run_spike(scratch: Path) -> dict[str, Any]:
    """Drive the agentic loop. Returns a summary dict for the verdict."""
    messages: list[dict[str, Any]] = [
        {"role": "system", "content": SYSTEM_PROMPT},
        {"role": "user", "content": TASK_PROMPT},
    ]

    summary: dict[str, Any] = {
        "iterations": 0,
        "total_model_latency_s": 0.0,
        "write_file_calls": 0,
        "run_bash_calls": 0,
        "calc_py_exists": False,
        "test_ran": False,
        "test_passed": False,
        "stopped_reason": "max_iters",
    }

    for i in range(1, MAX_ITERS + 1):
        summary["iterations"] = i
        banner(f"ITERATION {i}: model turn")
        try:
            msg, dt = chat(messages)
        except (urllib.error.URLError, TimeoutError) as exc:
            print(f"HTTP ERROR talking to ollama: {exc!r}", flush=True)
            summary["stopped_reason"] = f"http_error: {exc!r}"
            break
        summary["total_model_latency_s"] += dt
        print(f"model_latency_s={dt:.1f}", flush=True)

        content = msg.get("content", "")
        tool_calls = msg.get("tool_calls") or []
        if content:
            print(f"model_content: {trunc(str(content), 1200)}", flush=True)
        print(f"tool_calls: {len(tool_calls)}", flush=True)

        # Append the assistant turn verbatim so tool results link back to it.
        messages.append(msg)

        if not tool_calls:
            print("(no tool calls -> model considers task done)", flush=True)
            summary["stopped_reason"] = "model_finished"
            break

        for tc in tool_calls:
            fn = tc.get("function", {})
            name = fn.get("name", "")
            raw_args = fn.get("arguments", {})
            # ollama returns arguments as a dict already; tolerate a JSON str.
            if isinstance(raw_args, str):
                try:
                    args = json.loads(raw_args)
                except json.JSONDecodeError:
                    args = {}
            else:
                args = dict(raw_args)

            print(f"\n-> TOOL CALL: {name}({_fmt_args(args)})", flush=True)
            if name == "write_file":
                summary["write_file_calls"] += 1
            elif name == "run_bash":
                summary["run_bash_calls"] += 1

            result = dispatch_tool(scratch, name, args)
            print(f"<- TOOL RESULT:\n{trunc(result, 1500)}", flush=True)

            messages.append({"role": "tool", "content": result})

    # --- objective post-run checks (do not trust the model's self-report) --
    calc_py = scratch / "calc.py"
    summary["calc_py_exists"] = calc_py.exists()
    if calc_py.exists():
        summary["calc_py_content"] = calc_py.read_text(encoding="utf-8")

    # Independently run the test ourselves to verify the claim.
    test_file = scratch / "test_calc.py"
    if calc_py.exists() and test_file.exists():
        banner("INDEPENDENT VERIFICATION: re-run pytest ourselves")
        verify = subprocess.run(
            [sys.executable, "-m", "pytest", "-q", "test_calc.py"],
            cwd=str(scratch),
            capture_output=True,
            text=True,
            timeout=BASH_TIMEOUT_S,
        )
        summary["test_ran"] = True
        summary["test_passed"] = verify.returncode == 0
        summary["verify_exit_code"] = verify.returncode
        print(f"verify_exit_code={verify.returncode}", flush=True)
        print(f"--- stdout ---\n{trunc(verify.stdout)}", flush=True)
        if verify.stderr.strip():
            print(f"--- stderr ---\n{trunc(verify.stderr)}", flush=True)

    return summary


def _fmt_args(args: dict[str, Any]) -> str:
    parts = []
    for k, v in args.items():
        sval = str(v)
        if len(sval) > 80:
            sval = sval[:80] + "..."
        parts.append(f"{k}={sval!r}")
    return ", ".join(parts)


def main() -> int:
    banner("OSS8 SPIKE: agentic open-coder loop on qwen2.5:7b-instruct (ollama)")
    print(f"model={MODEL}", flush=True)
    print(f"endpoint={OLLAMA_URL}", flush=True)
    print(f"max_iters={MAX_ITERS}", flush=True)

    with tempfile.TemporaryDirectory(prefix="oss8_spike_") as td:
        scratch = Path(td)
        print(f"scratch_dir={scratch}", flush=True)
        summary = run_spike(scratch)

    banner("VERDICT")
    for key in (
        "iterations",
        "total_model_latency_s",
        "write_file_calls",
        "run_bash_calls",
        "stopped_reason",
        "calc_py_exists",
        "test_ran",
        "test_passed",
    ):
        print(f"{key} = {summary.get(key)}", flush=True)
    if "calc_py_content" in summary:
        print(f"\ncalc.py the model wrote:\n{summary['calc_py_content']}", flush=True)

    file_edit_ok = bool(summary.get("calc_py_exists"))
    test_ok = bool(summary.get("test_passed"))
    print(
        f"\nSUMMARY: file_edit={'YES' if file_edit_ok else 'NO'} "
        f"test_passed={'YES' if test_ok else 'NO'} "
        f"model_latency_s={summary.get('total_model_latency_s', 0.0):.1f}",
        flush=True,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
