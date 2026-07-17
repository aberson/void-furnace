"""Shared, provider-agnostic helpers for the agentic coder adapters.

Phase OMR Step 4 (OMR4): this module is the SINGLE SOURCE OF TRUTH for
the security-sensitive + parsing-sensitive machinery that every agentic
tool-use adapter needs, regardless of wire protocol (Ollama's
``/api/chat`` vs llama.cpp's OpenAI-compatible
``/v1/chat/completions``):

  - the ``write_file`` / ``run_bash`` tool schemas advertised to the model
    (:data:`_TOOLS`) + the system framing (:data:`_SYSTEM_PROMPT`);
  - argument coercion (:func:`_coerce_args`);
  - the conservative TEXT-tool-call recovery
    (:func:`_extract_tool_calls_from_content` + its helpers) hardened on
    the substrate in Phase OSS Step 15;
  - the path-confined ``write_file`` executor (:func:`_tool_write_file`);
  - the ``run_bash`` executor (:func:`_tool_run_bash`) and its
    process-tree-kill discipline (:func:`_kill_process_tree`);
  - the dispatch wrapper (:func:`_dispatch_tool`) that keeps every tool
    failure in the transcript rather than crashing the factory tick;
  - the iteration-cap + temperature resolvers (:func:`_resolve_max_iters`
    / :func:`_resolve_temperature`), which read identically-named
    ``params`` knobs for any provider.

These were lifted VERBATIM (behavior-preserving, no logic change) out of
:mod:`void_furnace.models.ollama_agentic` so a second agentic adapter
(:mod:`void_furnace.models.llamacpp_agentic`) reuses ONE definition of
the path-confinement guard, the process-tree kill, and the text-recovery
heuristic. Duplicating any of those across two adapter files would be a
one-source-of-truth violation (the workspace's
``code-quality.md`` § "One source of truth for data-shape constants"
applies equally to security-sensitive logic): the two copies would drift
and a fix to one (e.g. the Step-15 recovery hardening) would silently
miss the other.

Provider-specific wire bits (the chat transport, endpoint resolution,
the per-protocol token mapping, the ``invoke`` loop) stay in each
adapter module -- only the protocol-agnostic helpers live here.

KDD-2 holdout principle: unaffected -- these helpers are the *coder*
side; they never read the critic prompt template. KDD-11: credential-
free -- no helper reads any API key. KDD-13 subprocess discipline: the
``run_bash`` tool is the DOCUMENTED EXCEPTION (``shell=True`` on a
model-emitted string bounded by ``cwd`` + a hard timeout + the
downstream protected-files gate); see :func:`_tool_run_bash`.
"""

from __future__ import annotations

import ast
import json
import logging
import os
import signal
import subprocess
from pathlib import Path
from typing import Any, Final

logger = logging.getLogger(__name__)

# Transcript truncation budget for tool-result echoes (keeps the loop
# transcript bounded even when a build command spews megabytes). The
# model still receives the truncated result; the FULL file write already
# landed on disk regardless of echo length.
_RESULT_ECHO_LIMIT: Final[int] = 4000

# Grace period between the SIGTERM and the SIGKILL when killing a timed-out
# ``run_bash`` process tree (mirrors
# :data:`subprocess_runner.DEFAULT_SIGKILL_GRACE_S` shape; short because the
# tool already blew its wall-clock budget). After SIGTERM we wait this long
# for a clean group exit, then SIGKILL the survivors.
_BASH_KILL_GRACE_S: Final[float] = 5.0

# Defaults when ``assignment.params`` omits these knobs. ``temperature=
# 0.0`` matches the substrate's deterministic-by-default posture;
# ``max_iters=8`` matches the Step 8 spike's cap (enough to write two
# files + run a test + summarize without unbounded looping).
_DEFAULT_MAX_ITERS: Final[int] = 8
_DEFAULT_TEMPERATURE: Final[float] = 0.0

# Tool schemas advertised to the model on every chat call. Lifted
# verbatim from the Step 8 spike (proven shape). The OpenAI function-tool
# schema is identical for Ollama's ``/api/chat`` and llama.cpp's
# ``/v1/chat/completions`` -- both accept this exact ``tools`` array.
_TOOLS: Final[list[dict[str, Any]]] = [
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

# System framing prepended to the coder prompt so the open model knows it
# is in a tool-use loop. The actual task text is the ``prompt`` arg.
_SYSTEM_PROMPT: Final[str] = (
    "You are a coding agent. You have two tools: write_file(path, content) and "
    "run_bash(cmd). Use them to complete the task. Work step by step: call one "
    "tool at a time and read each tool result before deciding the next call. "
    "When the task is fully done, reply with a short plain-text summary and DO "
    "NOT call any more tools."
)

# Tool names the lenient recovery accepts from message TEXT. A JSON object
# naming anything else is ignored.
_KNOWN_TOOL_NAMES: Final[frozenset[str]] = frozenset({"write_file", "run_bash"})


def _trunc(text: str, limit: int = _RESULT_ECHO_LIMIT) -> str:
    """Truncate ``text`` to ``limit`` chars with a marker (transcript-only)."""
    if len(text) <= limit:
        return text
    return text[:limit] + f"\n... [truncated {len(text) - limit} chars]"


def _coerce_args(raw_args: Any) -> dict[str, Any]:
    """Coerce a tool call's ``arguments`` into a dict.

    Ollama returns ``arguments`` as a dict already; OpenAI-shaped
    ``tool_calls`` return ``arguments`` as a JSON STRING. Both forms (and
    a malformed payload) are tolerated. Non-dict / unparseable input
    yields an empty dict so the tool implementation surfaces a clear
    "missing required field" error instead of crashing the loop.
    """
    if isinstance(raw_args, dict):
        return dict(raw_args)
    if isinstance(raw_args, str):
        try:
            parsed = json.loads(raw_args)
        except json.JSONDecodeError:
            return {}
        return dict(parsed) if isinstance(parsed, dict) else {}
    return {}


def _strip_leading_code_fence(text: str) -> str:
    """Drop a leading markdown code-fence line (``` or ```json) if the text
    opens with one, so the JSON that follows can be decoded from the start.

    Only a fence at the very START is removed; a fence buried in prose is
    left in place (the caller then sees non-JSON-leading text and declines to
    recover). The matching trailing fence need not be removed -- the caller
    decodes only the FIRST JSON value and ignores any trailing text.
    """
    s = text.lstrip()
    if s.startswith("```"):
        newline = s.find("\n")
        if newline != -1:
            return s[newline + 1 :]
    return s


def _normalize_text_tool_call(obj: Any) -> dict[str, Any] | None:
    """Normalize one parsed JSON value into a structured tool-call dict
    ``{"function": {"name": <str>, "arguments": <any>}}`` IF it names a
    KNOWN tool, else ``None``.

    Accepts both shapes small local models emit as text:
      - bare:    ``{"name": "write_file", "arguments": {...}}``
      - wrapped: ``{"function": {"name": "write_file", "arguments": {...}}}``
    ``"parameters"`` is tolerated as an alias for ``"arguments"``. Argument
    coercion (dict / JSON-string / garbage) is left to :func:`_coerce_args`
    at dispatch time, unchanged.
    """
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


def _loads_python_literal(body: str) -> Any:
    """Parse ``body`` as a Python literal, returning ``None`` on any failure.

    Fallback for tool-call text that small local models emit as a PYTHON
    literal instead of valid JSON: a ``write_file`` whose multi-line
    ``content`` uses a triple-quoted or single-quoted string is invalid JSON
    but a valid Python ``dict`` literal. :func:`ast.literal_eval` parses
    literals ONLY (no code execution, KDD-13-safe). Unlike ``raw_decode`` it
    requires the WHOLE body to be one literal (no trailing prose), which
    matches the observed shape -- the model emits the call as the entire
    message ``content``. Every failure (bad syntax, non-literal nodes,
    pathological nesting) is swallowed to ``None`` so recovery declines
    exactly as the strict-JSON path does.
    """
    try:
        return ast.literal_eval(body)
    except (ValueError, SyntaxError, RecursionError, MemoryError, TypeError):
        return None


def _extract_tool_calls_from_content(content: str) -> list[dict[str, Any]]:
    """Recover tool calls a model emitted as TEXT in its message ``content``
    instead of as structured ``tool_calls``.

    Small local models (e.g. ``qwen2.5-coder:7b``) frequently print a
    ``{"name": "write_file", "arguments": {...}}`` blob in ``content`` and
    emit ZERO structured ``tool_calls`` -- the function-calling path is
    unreliable on small models (Ollama) and reportedly flaky on the
    Qwen3.x-35B llama.cpp tool-call parser too. Without this recovery the
    agentic loop sees no tool calls, declares the task "done", and writes
    nothing -- the Phase OSS Step 13 soak's ``coder.no_diff`` on 100% of
    attempts.

    INTENTIONALLY CONSERVATIVE: recovery fires only when ``content`` *begins
    with* a tool-call JSON value -- a bare object, the wrapped
    ``{"function": {...}}`` form, or a JSON list of them, optionally behind a
    single leading code fence. It deliberately does NOT scan prose for an
    embedded tool call, because a model's *summary* that narrates or quotes a
    call it already made (``Done. I ran {"name": "run_bash", ...}``) must NOT
    be re-executed: re-running a narrated ``run_bash`` is non-idempotent and
    potentially destructive, and re-issuing a write burns the whole
    ``max_iters`` budget on a finished task. So "content contains a tool
    call" is not enough -- the content must BEGIN with one.

    Returns ``[]`` when the content does not begin with tool-call JSON
    (including a genuine plain-text "done" summary), so the loop terminates as
    before. A strict-JSON decode failure falls back to a Python-literal parse
    (:func:`_loads_python_literal`) to recover the triple-/single-quoted tool
    calls small models emit as invalid JSON; if that also fails the result is
    ``[]`` so this never raises into the agentic loop (KDD-13: keep failures
    out of the tick).
    """
    body = _strip_leading_code_fence(content).lstrip()
    if not body or body[0] not in "{[":
        return []
    try:
        value, _end = json.JSONDecoder().raw_decode(body)
    except (json.JSONDecodeError, RecursionError):
        # Small models often emit a tool call as a PYTHON literal (triple- or
        # single-quoted string content) rather than valid JSON; json.loads
        # rejects it. Fall back to ast.literal_eval. Substrate-observed: the
        # v3 qwen2.5-coder:7b soak no_diff'd 6+ times this way (Phase OSS-F).
        value = _loads_python_literal(body)
        if value is None:
            return []
    candidates = value if isinstance(value, list) else [value]
    calls: list[dict[str, Any]] = []
    for cand in candidates:
        norm = _normalize_text_tool_call(cand)
        if norm is not None:
            calls.append(norm)
    return calls


def _tool_write_file(cwd: Path, args: dict[str, Any]) -> str:
    """Execute ``write_file`` CONFINED to ``cwd``. Returns a result string.

    Path confinement: resolve the target and verify it stays inside the
    resolved ``cwd`` via ``relative_to`` -- refuses ``../`` escapes and
    absolute paths pointing outside ``cwd``. File writes have no
    legitimate reason to escape the working tree, so this is a HARD
    refusal (unlike ``run_bash``, whose shell-string trust model is
    bounded by ``cwd``+timeout+the downstream gate).
    """
    rel = str(args.get("path", "")).strip()
    content = args.get("content", "")
    if not isinstance(content, str):
        content = json.dumps(content)
    if not rel:
        return "ERROR: write_file called with empty path"
    cwd_resolved = cwd.resolve()
    target = (cwd_resolved / rel).resolve()
    try:
        target.relative_to(cwd_resolved)
    except ValueError:
        return f"ERROR: refused to write outside working directory: {rel!r}"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(content, encoding="utf-8")
    return f"OK: wrote {len(content)} bytes to {rel}"


def _kill_process_tree(proc: subprocess.Popen[str]) -> None:
    """Kill ``proc`` AND every grandchild it spawned (POSIX: the whole
    process group; Windows: best-effort direct kill).

    The model composes its own shell strings (``shell=True``), so a
    timed-out ``run_bash`` may have backgrounded a server, launched
    ``pytest``/``npm``, or otherwise spawned grandchildren. Killing only
    the direct shell child (``proc.kill()``) leaves those orphaned on the
    substrate. On POSIX we launch with ``start_new_session=True`` so the
    shell + all its descendants share a process group, then signal the
    group: SIGTERM (grace) -> SIGKILL the survivors. On Windows (no
    ``os.killpg``) we fall back to ``proc.kill()`` -- the production
    substrate is WSL2 (POSIX), so the group path is the load-bearing one.
    """
    # ``os.killpg`` / ``os.getpgid`` / ``signal.SIGKILL`` are POSIX-only;
    # the ``hasattr`` + ``os.name`` guard makes them safe at runtime, and
    # the ``# type: ignore[attr-defined]`` silences mypy under the Windows
    # platform stubs (the dev machine) where these names are absent. The
    # production substrate is WSL2 (POSIX), so this is the live path.
    if hasattr(os, "killpg") and os.name == "posix":
        try:
            pgid = os.getpgid(proc.pid)  # type: ignore[attr-defined, unused-ignore]
        except (ProcessLookupError, OSError):
            # Process already gone; nothing to signal.
            return
        try:
            os.killpg(pgid, signal.SIGTERM)
        except (ProcessLookupError, OSError):
            return
        try:
            proc.wait(timeout=_BASH_KILL_GRACE_S)
            return
        except subprocess.TimeoutExpired:
            pass
        try:
            os.killpg(pgid, signal.SIGKILL)  # type: ignore[attr-defined, unused-ignore]
        except (ProcessLookupError, OSError):
            return
    else:
        # Windows / no process-group support: kill the direct child.
        proc.kill()


def _tool_run_bash(cwd: Path, args: dict[str, Any], timeout_s: int) -> str:
    """Execute ``run_bash`` inside ``cwd`` with a hard ``timeout_s``.

    KDD-13 documented exception: ``shell=True`` on a model-emitted string.
    Bounded by (a) ``cwd`` (a fresh per-run clone in production), (b) the
    hard timeout, (c) the downstream protected-files gate. See the module
    docstring.

    On timeout, the WHOLE process tree is killed (not just the direct
    shell child) so grandchildren the model composed -- pytest, npm, a
    backgrounded server -- don't survive as orphans on the substrate.
    Mirrors :mod:`subprocess_runner`'s SIGTERM->SIGKILL kill discipline;
    see :func:`_kill_process_tree`. The tool-result contract is unchanged:
    a timeout still returns ``"ERROR: command timed out after {timeout_s}s"``.
    """
    cmd = str(args.get("cmd", "")).strip()
    if not cmd:
        return "ERROR: run_bash called with empty cmd"
    # ``start_new_session=True`` puts the shell + every descendant in a
    # fresh process group on POSIX so a timeout can signal them all at
    # once. It is a no-op kwarg on Windows (ignored by Popen there).
    proc = subprocess.Popen(  # noqa: S602 -- KDD-13 documented agentic-coder exception
        cmd,
        shell=True,
        cwd=str(cwd),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        start_new_session=True,
    )
    try:
        stdout, stderr = proc.communicate(timeout=timeout_s)
    except subprocess.TimeoutExpired:
        _kill_process_tree(proc)
        # Drain whatever the kernel left in the pipes so the FDs close and
        # the child is reaped; the result is discarded (the contract is the
        # fixed timeout string regardless of partial output).
        try:
            proc.communicate(timeout=_BASH_KILL_GRACE_S)
        except (subprocess.TimeoutExpired, ValueError, OSError):
            pass
        return f"ERROR: command timed out after {timeout_s}s"
    return (
        f"exit_code={proc.returncode}\n"
        f"--- stdout ---\n{_trunc(stdout)}\n"
        f"--- stderr ---\n{_trunc(stderr)}"
    )


def _dispatch_tool(cwd: Path, name: str, args: dict[str, Any], timeout_s: int) -> str:
    """Dispatch a model tool call, returning the tool-result string.

    The adapter's whole posture is "keep every failure in the transcript"
    (KDD-13): an unexpected environment error inside a tool -- a
    ``PermissionError`` / disk-full ``OSError`` mid ``write_file``, a
    ``FileNotFoundError`` from a vanished ``cwd`` in ``run_bash`` -- must
    become a tool-result string fed back to the model, NOT propagate out
    of :meth:`invoke` and crash the factory tick. We catch ``Exception``
    (which deliberately EXCLUDES ``KeyboardInterrupt`` / ``SystemExit``,
    since those subclass ``BaseException``) so an operator Ctrl-C or a
    process-exit signal still aborts the loop.
    """
    try:
        if name == "write_file":
            return _tool_write_file(cwd, args)
        if name == "run_bash":
            return _tool_run_bash(cwd, args, timeout_s)
        return f"ERROR: unknown tool {name!r}"
    except Exception as exc:  # noqa: BLE001 -- keep the failure in the transcript, not the tick
        logger.warning(
            json.dumps(
                {
                    "event": "models._agentic_tools.tool_failed",
                    "tool": name,
                    "error_type": type(exc).__name__,
                    "error": str(exc),
                }
            )
        )
        return f"ERROR: {name or 'tool'} failed: {type(exc).__name__}: {exc}"


def _resolve_max_iters(params: Any) -> int:
    """Resolve ``max_iters`` from ``params`` (default 8). Coerces to a
    positive int; a malformed / non-positive value falls back to the
    default so the loop always has a sane termination cap."""
    raw = params.get("max_iters", _DEFAULT_MAX_ITERS)
    if isinstance(raw, bool) or not isinstance(raw, int):
        return _DEFAULT_MAX_ITERS
    return raw if raw > 0 else _DEFAULT_MAX_ITERS


def _resolve_temperature(params: Any) -> float:
    """Resolve ``temperature`` from ``params`` (default 0.0). A malformed
    value falls back to the deterministic default."""
    raw = params.get("temperature", _DEFAULT_TEMPERATURE)
    if isinstance(raw, bool) or not isinstance(raw, int | float):
        return _DEFAULT_TEMPERATURE
    return float(raw)


def _fmt_args(args: dict[str, Any]) -> str:
    """Render tool-call args for the transcript, truncating long values."""
    parts = []
    for k, v in args.items():
        sval = str(v)
        if len(sval) > 80:
            sval = sval[:80] + "..."
        parts.append(f"{k}={sval!r}")
    return ", ".join(parts)
