"""OllamaAgenticAdapter -- ModelClient driving an agentic tool-use loop on
a LOCAL Ollama model.

Phase OSS Step 9 (OSS9): productizes the Step 8 spike's chosen Path (a)
-- a minimal hand-rolled function-calling loop on an open-weight model
served by Ollama's ``/api/chat`` API -- into the
:class:`~void_furnace.models.protocol.ModelClient` Protocol so a future
``coder`` role assigned ``provider="ollama_agentic"`` (Steps 11/12)
routes through the same factory + invoke surface as the cloud providers.
The proven prototype lives at ``scripts/spikes/oss8_open_coder_spike.py``;
this module lifts its loop verbatim in shape (tool schemas, the chat
POST, the ``tool_calls`` dispatch, the edit -> observe -> repeat loop,
the path-confinement guard) and wraps it in the production seam.

Unlike :class:`~void_furnace.models.ollama.OllamaAdapter` (a thin
delegation to ``ollama run <model>`` for the single-shot retro role),
this adapter implements the LOOP itself: it advertises ``write_file``
and ``run_bash`` tools to the model, executes each tool call the model
emits inside ``cwd``, feeds the results back, and repeats until the
model stops emitting tool calls (or a ``max_iters`` cap). The model
edits files + runs tests in the cloned target tree exactly like the
existing claude-CLI coder, then the verdict is left to the downstream
critic/validator gate.

Wire surface (Ollama 0.x ``/api/chat``, function calling, stream=false):

    POST http://127.0.0.1:11434/api/chat
    Content-Type: application/json

    Request body:
      {
        "model": "<assignment.model_id>",
        "stream": false,
        "messages": [ ... running message list ... ],
        "tools": [ write_file schema, run_bash schema ],
        "options": {"temperature": 0.0}
      }

    Response body (the ``message`` block is what the transport returns):
      {
        "message": {
          "role": "assistant",
          "content": "...",
          "tool_calls": [
            {"function": {"name": "write_file", "arguments": {...}}}
          ]
        },
        "prompt_eval_count": N,   # -> input_tokens (summed across turns)
        "eval_count": M,          # -> output_tokens (summed across turns)
        ...
      }

KDD-2 holdout principle is unaffected: this adapter is the *coder* side.
It NEVER reads the critic prompt template -- it only runs the agentic
loop on the prompt it is handed. The holdout invariant stays enforced by
the critic prompt's function signature + its unit test, not here.

KDD-11 OAuth-wins is preserved: this adapter reads NO API credentials.
Ollama runs locally without an API key. The HTTP host/endpoint is a
plain ``http://127.0.0.1:11434`` loopback (overridable via
``assignment.params["host"]`` / ``["endpoint"]`` for non-default
installs); no env var is consulted.

KDD-13 subprocess discipline -- DOCUMENTED EXCEPTION: the ``run_bash``
tool executes model-emitted shell strings with ``shell=True`` confined
to ``cwd`` with a hard ``timeout_s``. This is the same agentic-coder
trust model as the existing claude-CLI coder (which also runs bash in
its working tree); the model is *expected* to run tests + build commands
it composes itself, so the args cannot be pre-tokenized into a
``shell=False`` list. The blast radius is bounded by (a) ``cwd`` being a
fresh per-run clone, (b) the hard timeout -- which on expiry kills the
WHOLE process group (POSIX ``start_new_session=True`` + ``os.killpg``,
SIGTERM->SIGKILL) so backgrounded grandchildren (pytest, npm, a spawned
server) don't survive as orphans on the substrate; mirrors
:mod:`subprocess_runner`'s kill discipline -- and (c) the downstream
protected-files allowlist enforced by the critic/validator gate -- this
adapter does NOT duplicate that allowlist (single source of truth lives
in the gate). ``write_file`` IS confined (resolve() + relative_to)
because file writes have no legitimate reason to escape ``cwd``.

Test injection: production calls ``invoke()`` without any transport
kwarg (the kwarg is not on the :class:`ModelClient` Protocol). Tests
that need scripted model turns with NO live model monkeypatch the
module attribute :data:`_default_chat_transport`
(``monkeypatch.setattr(
"void_furnace.models.ollama_agentic._default_chat_transport",
fake_transport)``) -- the mirror of
:data:`void_furnace.models.ollama._default_runner`. The transport is a
callable POSTing ONE ``/api/chat`` turn and returning the parsed
``message`` dict plus a ``(input_tokens, output_tokens)`` pair.
"""

from __future__ import annotations

import json
import logging
import time
import urllib.error
import urllib.request
from collections.abc import Callable
from pathlib import Path
from typing import Any, Final

# Shared, provider-agnostic agentic helpers (Phase OMR Step 4). These were
# lifted VERBATIM out of this module into :mod:`_agentic_tools` so the
# llama.cpp agentic adapter reuses ONE definition of the path-confinement
# guard, the process-tree kill, the conservative text-tool-call recovery,
# and the param resolvers. They are RE-EXPORTED below (``_TOOLS`` etc.)
# so existing test references via ``ollama_agentic._foo`` keep resolving --
# preserving the Part-A regression gate (no behavior change).
from void_furnace.models._agentic_tools import (
    _BASH_KILL_GRACE_S,
    _DEFAULT_MAX_ITERS,
    _DEFAULT_TEMPERATURE,
    _KNOWN_TOOL_NAMES,
    _RESULT_ECHO_LIMIT,
    _SYSTEM_PROMPT,
    _TOOLS,
    _coerce_args,
    _dispatch_tool,
    _extract_tool_calls_from_content,
    _fmt_args,
    _kill_process_tree,
    _normalize_text_tool_call,
    _resolve_max_iters,
    _resolve_temperature,
    _strip_leading_code_fence,
    _tool_run_bash,
    _tool_write_file,
    _trunc,
)
from void_furnace.models.protocol import RoleAssignment
from void_furnace.run_dir import RunDir
from void_furnace.types import RoleResult

logger = logging.getLogger(__name__)

# Re-export the shared helpers so ``ollama_agentic._foo`` import paths used
# by existing tests (and any downstream caller) keep resolving after the
# Phase OMR Step 4 extraction. Listing them in ``__all__`` also documents
# the shared surface and silences "imported but unused" lints.
__all__ = [
    "ChatTransport",
    "OllamaAgenticAdapter",
    "_BASH_KILL_GRACE_S",
    "_DEFAULT_MAX_ITERS",
    "_DEFAULT_TEMPERATURE",
    "_KNOWN_TOOL_NAMES",
    "_RESULT_ECHO_LIMIT",
    "_SYSTEM_PROMPT",
    "_TOOLS",
    "_coerce_args",
    "_default_chat_transport",
    "_dispatch_tool",
    "_extract_tool_calls_from_content",
    "_fmt_args",
    "_http_chat_transport",
    "_kill_process_tree",
    "_normalize_text_tool_call",
    "_resolve_endpoint",
    "_resolve_max_iters",
    "_resolve_options",
    "_resolve_temperature",
    "_strip_leading_code_fence",
    "_tool_run_bash",
    "_tool_write_file",
    "_trunc",
]

# Ollama-specific endpoint defaults (this module's wire surface). The
# shared param resolvers + tool helpers live in :mod:`_agentic_tools`.
_DEFAULT_HOST: Final[str] = "http://127.0.0.1:11434"
# Path appended to ``host`` to form the chat endpoint. ``endpoint`` (a
# full URL) overrides host+path entirely when supplied.
_CHAT_PATH: Final[str] = "/api/chat"


# Transport type: a callable that POSTs ONE /api/chat turn. Given the
# endpoint URL, the model name, the running message list, the tool
# schemas, the Ollama options dict (temperature + optional num_ctx /
# num_predict), and a per-call timeout, it returns
#   (message_dict, input_tokens_this_turn, output_tokens_this_turn).
# ``message_dict`` is Ollama's ``message`` block (``content`` +
# optional ``tool_calls``). Tests monkeypatch :data:`_default_chat_transport`
# with a scripted stub so the loop runs with NO live model.
ChatTransport = Callable[
    [str, str, list[dict[str, Any]], list[dict[str, Any]], dict[str, Any], int],
    "tuple[dict[str, Any], int, int]",
]


def _resolve_options(params: Any, temperature: float) -> dict[str, Any]:
    """Build the Ollama ``options`` dict from ``assignment.params``.

    Always sets ``temperature``. Conditionally adds ``num_ctx`` (from
    ``params["num_ctx"]``) and ``num_predict`` (from ``params["max_tokens"]``)
    when present and positive. Unknown keys are not forwarded (Ollama silently
    ignores unknown options, but keeping the dict narrow avoids surprises).
    """
    options: dict[str, Any] = {"temperature": temperature}
    num_ctx_raw = params.get("num_ctx") if hasattr(params, "get") else None
    if isinstance(num_ctx_raw, int) and not isinstance(num_ctx_raw, bool) and num_ctx_raw > 0:
        options["num_ctx"] = num_ctx_raw
    max_tokens_raw = params.get("max_tokens") if hasattr(params, "get") else None
    if (
        isinstance(max_tokens_raw, int)
        and not isinstance(max_tokens_raw, bool)
        and max_tokens_raw > 0
    ):
        options["num_predict"] = max_tokens_raw
    return options


def _http_chat_transport(
    endpoint: str,
    model: str,
    messages: list[dict[str, Any]],
    tools: list[dict[str, Any]],
    options: dict[str, Any],
    timeout_s: int,
) -> tuple[dict[str, Any], int, int]:
    """POST one ``/api/chat`` turn to a live Ollama server.

    Returns ``(message, input_tokens, output_tokens)`` where ``message``
    is the parsed ``message`` block and the token counts are this turn's
    ``prompt_eval_count`` / ``eval_count`` (0 when absent). Raises
    :class:`urllib.error.URLError` / :class:`TimeoutError` /
    :class:`json.JSONDecodeError` on transport/parse failure -- the
    loop catches these and surfaces a non-zero exit.

    This is the production transport. Tests rebind
    :data:`_default_chat_transport` to a scripted stub instead so the
    suite never touches a live model or the network.
    """
    payload = {
        "model": model,
        "stream": False,
        "messages": messages,
        "tools": tools,
        "options": options,
    }
    req = urllib.request.Request(
        endpoint,
        data=json.dumps(payload).encode("utf-8"),
        method="POST",
        headers={"Content-Type": "application/json"},
    )
    with urllib.request.urlopen(req, timeout=timeout_s) as resp:  # noqa: S310 -- loopback Ollama
        data = json.loads(resp.read().decode("utf-8"))
    if not isinstance(data, dict):
        raise RuntimeError(
            f"ollama /api/chat response not a JSON object (got {type(data).__name__})"
        )
    message = data.get("message")
    msg: dict[str, Any] = message if isinstance(message, dict) else {}
    inp = data.get("prompt_eval_count")
    out = data.get("eval_count")
    inp_int = inp if isinstance(inp, int) and not isinstance(inp, bool) else 0
    out_int = out if isinstance(out, int) and not isinstance(out, bool) else 0
    return msg, inp_int, out_int


# Module-level binding the adapter calls into. Tests monkeypatch this
# attribute to inject a scripted stub; production reads the real
# :func:`_http_chat_transport`. Kept intentionally NOT-Final because
# monkeypatch must be able to rebind it. Mirror of
# :data:`void_furnace.models.ollama._default_runner`.
_default_chat_transport: ChatTransport = _http_chat_transport


def _resolve_endpoint(params: Any) -> str:
    """Resolve the chat endpoint URL from ``assignment.params``.

    Precedence: ``params["endpoint"]`` (a full URL) > ``params["host"]``
    + :data:`_CHAT_PATH` > :data:`_DEFAULT_HOST` + :data:`_CHAT_PATH`.
    Non-str values fall back to the default (defends against a malformed
    TOML int leaking through the params Mapping).
    """
    endpoint_raw = params.get("endpoint")
    if isinstance(endpoint_raw, str) and endpoint_raw:
        return endpoint_raw
    host_raw = params.get("host")
    host = host_raw if isinstance(host_raw, str) and host_raw else _DEFAULT_HOST
    return host.rstrip("/") + _CHAT_PATH


class OllamaAgenticAdapter:
    """ModelClient implementation driving an agentic tool-use loop on a
    local Ollama model.

    Stateless w.r.t. the iteration -- one cached instance per process
    (see :func:`void_furnace.models.factory.get_client`). Per-call
    routing reads ``assignment.model_id`` (the Ollama model name, e.g.
    ``"qwen2.5:7b-instruct-q4_K_M"``) and optional ``assignment.params``:

      - ``max_iters`` (int, default 8): tool-loop iteration cap.
      - ``temperature`` (float, default 0.0): sampling temperature.
      - ``host`` (str, default ``"http://127.0.0.1:11434"``): Ollama base
        URL; :data:`_CHAT_PATH` is appended.
      - ``endpoint`` (str): a full chat URL that overrides ``host``.

    Unknown ``params`` keys are accepted and silently ignored so future
    tuning knobs can be added in ``models.toml`` without churning the
    Protocol.
    """

    # NOTE: declared as ``str`` (not ``Final[str]``) so it satisfies the
    # :class:`ModelClient` Protocol's settable-attribute contract --
    # mirror of :class:`DeepSeekAdapter.provider`.
    provider: str = "ollama_agentic"

    def __init__(self) -> None:
        # Stateless: no constructor-level config. ``params`` carries
        # per-call overrides honored in :meth:`invoke`. No API
        # credentials (local runtime, KDD-11).
        pass

    def invoke(
        self,
        role: str,
        prompt: str,
        *,
        assignment: RoleAssignment,
        cwd: Path,
        timeout_s: int,
        run_dir: RunDir | None = None,
        claude_bin: str | None = None,
    ) -> RoleResult:
        """Drive the agentic tool-use loop and return a :class:`RoleResult`.

        The loop: seed ``messages`` with the system framing + the task
        ``prompt``; on each iteration POST one ``/api/chat`` turn via
        :data:`_default_chat_transport` (the test seam); append the
        assistant turn; if it carried ``tool_calls`` execute each tool
        inside ``cwd``, append a ``{"role":"tool", ...}`` result for each,
        and continue; stop when the model returns no tool calls (done) or
        the ``max_iters`` cap is hit.

        ``claude_bin`` is an Anthropic-CLI-specific knob this adapter
        accepts-and-IGNORES per the :class:`ModelClient` Protocol contract
        (so workflows can thread ``Config.claude_bin`` through to whichever
        adapter is active without conditional dispatch).

        Returns:
            :class:`RoleResult` with:
              - ``stdout`` = the full loop transcript (each model turn,
                each tool call, each tool result) so run-dir persistence +
                any downstream parsing see the model's work.
              - ``stderr`` = empty on a completed loop; the error message
                on a transport/parse failure.
              - ``exit_code`` = 0 on a completed loop; non-zero if the loop
                errored (e.g. transport failure on the first turn).
              - ``duration_s`` = wall-clock across all turns + tool calls.
              - ``token_usage`` = ``prompt_eval_count`` summed -> input,
                ``eval_count`` summed -> output, ``cache_read_tokens=0``,
                ``source="ollama-agentic-token-count"`` when any tokens were
                reported, else ``"ollama-agentic-unreported"``. Both start
                with ``"ollama"`` so :mod:`void_furnace.cost` pins
                ``usd_signal=0`` (local, no marginal API cost).
              - ``killed`` = False always. The flag tracks an
                ADAPTER-LEVEL kill of the model turn (which this adapter
                never does). A ``run_bash`` timeout DOES fire a process-
                tree kill internally (see :func:`_kill_process_tree`) but
                that surfaces as a tool-result error string fed back to
                the model, not as ``killed=True`` -- the loop continues.
        """
        # claude_bin is Anthropic-specific; explicit ignore for grep
        # discovery + Protocol-tolerance regression check.
        _ = claude_bin  # noqa: F841 -- Protocol-required kwarg, unused by this adapter

        endpoint = _resolve_endpoint(assignment.params)
        max_iters = _resolve_max_iters(assignment.params)
        temperature = _resolve_temperature(assignment.params)
        options = _resolve_options(assignment.params, temperature)
        transport = _default_chat_transport

        messages: list[dict[str, Any]] = [
            {"role": "system", "content": _SYSTEM_PROMPT},
            {"role": "user", "content": prompt},
        ]
        transcript: list[str] = []
        total_input_tokens = 0
        total_output_tokens = 0
        any_tokens_reported = False
        exit_code = 0
        stderr = ""
        started = time.monotonic()

        for i in range(1, max_iters + 1):
            transcript.append(f"\n===== ITERATION {i}: model turn =====")
            try:
                msg, turn_input, turn_output = transport(
                    endpoint,
                    assignment.model_id,
                    messages,
                    _TOOLS,
                    dict(options),
                    timeout_s,
                )
            except (
                urllib.error.URLError,
                TimeoutError,
                json.JSONDecodeError,
                UnicodeDecodeError,
                RuntimeError,
                ValueError,
            ) as exc:
                exit_code = 1
                stderr = f"ollama_agentic transport failed on turn {i}: {type(exc).__name__}: {exc}"
                transcript.append(stderr)
                logger.warning(
                    json.dumps(
                        {
                            "event": "models.ollama_agentic.transport_failed",
                            "role": role,
                            "model_id": assignment.model_id,
                            "turn": i,
                            "error_type": type(exc).__name__,
                            "error": str(exc),
                        }
                    )
                )
                break

            total_input_tokens += turn_input
            total_output_tokens += turn_output
            if turn_input or turn_output:
                any_tokens_reported = True

            content = msg.get("content", "")
            tool_calls = msg.get("tool_calls") or []

            # Lenient recovery: small local models often emit their tool call
            # as a JSON blob in ``content`` with ZERO structured ``tool_calls``
            # (Ollama function-calling is unreliable on 7B-class models).
            # Without this the loop would see no tool calls, declare the task
            # "done", and write nothing -- the Step 13 soak's ``coder.no_diff``
            # on 100% of attempts. Recover them from the text and proceed.
            recovered_from_text = False
            if not tool_calls and content:
                recovered = _extract_tool_calls_from_content(str(content))
                if recovered:
                    tool_calls = recovered
                    recovered_from_text = True
                    # Inject the recovered calls into the assistant turn so the
                    # follow-up ``role:tool`` results link to a turn that HAS
                    # tool_calls (mirrors the structured path's message shape).
                    msg = {**msg, "tool_calls": tool_calls}

            if content:
                transcript.append(f"model_content: {_trunc(str(content), 1200)}")
            transcript.append(f"tool_calls: {len(tool_calls)}")
            if recovered_from_text:
                transcript.append(
                    f"(recovered {len(tool_calls)} tool call(s) from message content "
                    "-- model emitted them as text, not structured tool_calls)"
                )
                logger.info(
                    json.dumps(
                        {
                            "event": "models.ollama_agentic.recovered_text_tool_calls",
                            "role": role,
                            "model_id": assignment.model_id,
                            "turn": i,
                            "count": len(tool_calls),
                        }
                    )
                )

            # Append the assistant turn (carrying recovered tool_calls, if any)
            # so tool results link back to it.
            messages.append(msg)

            if not tool_calls:
                transcript.append("(no tool calls -> model considers task done)")
                break

            for tc in tool_calls:
                fn = tc.get("function", {}) if isinstance(tc, dict) else {}
                name = str(fn.get("name", "")) if isinstance(fn, dict) else ""
                raw_args = fn.get("arguments", {}) if isinstance(fn, dict) else {}
                args = _coerce_args(raw_args)
                transcript.append(f"\n-> TOOL CALL: {name}({_fmt_args(args)})")
                result = _dispatch_tool(cwd, name, args, timeout_s)
                transcript.append(f"<- TOOL RESULT:\n{_trunc(result, 1500)}")
                messages.append({"role": "tool", "content": result})
        else:
            # Loop fell through without `break` -> the max_iters cap was hit.
            transcript.append(f"(max_iters={max_iters} reached -> loop terminated)")

        duration_s = time.monotonic() - started
        stdout = "\n".join(transcript)

        source = (
            "ollama-agentic-token-count" if any_tokens_reported else "ollama-agentic-unreported"
        )
        token_usage: dict[str, int | str] = {
            "input_tokens": total_input_tokens,
            "output_tokens": total_output_tokens,
            "cache_read_tokens": 0,
            "source": source,
        }

        if run_dir is not None:
            try:
                run_dir.write_transcript(role, stdout, stderr)
            except OSError as exc:
                logger.warning(
                    "models.ollama_agentic.transcript_write_failed",
                    extra={"role": role, "run_id": run_dir.run_id, "error": str(exc)},
                )
            try:
                run_dir.update_exit_codes({role: exit_code})
            except OSError as exc:
                logger.warning(
                    "models.ollama_agentic.exit_codes_write_failed",
                    extra={"role": role, "run_id": run_dir.run_id, "error": str(exc)},
                )

        return RoleResult(
            stdout=stdout,
            stderr=stderr,
            exit_code=exit_code,
            duration_s=duration_s,
            token_usage=token_usage,
            killed=False,
        )
