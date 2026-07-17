"""LlamaCppAgenticAdapter -- ModelClient driving an agentic tool-use loop
on a LOCAL llama.cpp ``llama-server`` (the open coder).

Phase OMR Step 4 (OMR4): this is the open-coder adapter for the
llama.cpp runtime. It is the OpenAI-compatible sibling of
:class:`~void_furnace.models.ollama_agentic.OllamaAgenticAdapter`: same
agentic ``write_file`` / ``run_bash`` loop shape, but it talks to
``llama-server``'s OpenAI-compatible ``/v1/chat/completions`` endpoint
instead of Ollama's ``/api/chat``. The provider-agnostic machinery
(tool schemas, system framing, argument coercion, path-confined
``write_file``, ``run_bash`` + process-tree kill, the conservative
text-tool-call recovery, the iteration-cap + temperature resolvers)
lives in :mod:`void_furnace.models._agentic_tools` and is shared
verbatim with the Ollama agentic adapter -- ONE definition of the
security-sensitive logic, no duplication.

What is DIFFERENT here (the OpenAI wire surface -- the whole point of the
step):

  POST http://<host>:<port>/v1/chat/completions   (default 127.0.0.1:8080)
  Content-Type: application/json

  Request body (OpenAI-shaped -- NOT Ollama's ``options.{}`` nesting):
    {
      "model": "<model_id>",
      "stream": false,
      "messages": [ ... running message list ... ],
      "tools": [ write_file schema, run_bash schema ],
      "temperature": <float>,        # TOP-LEVEL (Ollama nests under options)
      "max_tokens": <int>,           # generation cap -- the LOAD-BEARING fix
      "num_ctx": <int>,    # best-effort (see note); set at server LAUNCH
      "batch":   <int>     # best-effort (see note); set at server LAUNCH
    }

  Response body (OpenAI-shaped):
    {
      "choices": [
        {"message": {"role": "assistant",
                     "content": "...",
                     "tool_calls": [
                        {"id": "call_x", "type": "function",
                         "function": {"name": "write_file",
                                      "arguments": "<JSON STRING>"}}]}}
      ],
      "usage": {"prompt_tokens": N, "completion_tokens": M, "total_tokens": K}
    }

Five OpenAI-vs-Ollama deltas this adapter carries:

  1. **max_tokens (THE fix).** The Ollama agentic adapter never sent a
     generation cap (feasibility doc Lever 1). This adapter threads
     ``max_tokens`` from ``params`` (key ``max_tokens``, falling back to
     ``num_predict``) into the OpenAI ``max_tokens`` field, defaulting to
     a generous :data:`_DEFAULT_MAX_TOKENS` (8192, matching
     :mod:`llamacpp`).

  2. **num_ctx / batch threaded best-effort.** When ``params`` carries
     ``num_ctx`` / ``batch`` they are added to the request body. NOTE:
     for ``llama-server`` the context size + batch size are set at SERVER
     LAUNCH (Step 1's ``--ctx-size`` / ``--batch-size``); these request
     fields are best-effort and MAY be ignored by the server. Threading
     them is harmless and satisfies the acceptance criterion (the real
     context control is the launch config; Step 2/15 confirm against the
     real binary).

  3. **Response parsing (OpenAI shape).** The assistant turn is
     ``choices[0].message`` (NOT a top-level ``message`` like Ollama).
     ``arguments`` inside OpenAI ``tool_calls`` is a JSON STRING (not a
     dict); the shared ``_coerce_args`` already handles the JSON-string
     form.

  4. **tool_call_id linkage (OpenAI requirement).** Each tool result
     message MUST be
     ``{"role": "tool", "tool_call_id": <call id>, "content": <result>}``.
     For the TEXT-RECOVERY path (recovered calls have no ``id``) a stable
     id ``call_recovered_<turn>_<idx>`` is synthesized and attached to
     BOTH the injected assistant ``tool_calls`` entry and the matching
     tool result, so the linkage is consistent.

  5. **Token usage (OpenAI shape).** Per-turn ``usage`` block
     ``{"prompt_tokens", "completion_tokens", "total_tokens"}`` (NOT
     Ollama's ``prompt_eval_count`` / ``eval_count``). Summed across
     turns. ``source = "llamacpp-agentic-token-count"`` when any tokens
     are reported else ``"llamacpp-agentic-unreported"`` -- both start
     with ``"llamacpp"`` so :func:`cost.CostLedger.record` pins
     ``usd_signal=0`` (local, no marginal API cost).

The text-tool-call recovery (:func:`_agentic_tools._extract_tool_calls_from_content`)
is KEPT in the loop exactly as the Ollama adapter wires it -- defense in
depth: the llama.cpp tool-call parser is reported flaky on Qwen3.x-35B
(plan risk table). The recovery + ``--jinja``-produced structured calls
are belt-and-suspenders.

KDD-2 holdout principle: unaffected -- this adapter is the *coder* side.
It NEVER reads the critic prompt template. KDD-11: credential-free --
llama-server runs locally with no API key; the only header is
``Content-Type: application/json``, no ``Authorization``. KDD-13
subprocess discipline -- the ``run_bash`` tool is the DOCUMENTED
EXCEPTION (``shell=True`` on a model-emitted string bounded by ``cwd`` +
a hard timeout + the downstream protected-files gate); the executor +
its process-tree kill live in :mod:`_agentic_tools`.

Test injection: production calls ``invoke()`` without any transport
kwarg. Tests that need scripted model turns with NO live model
monkeypatch the module attribute :data:`_default_chat_transport`
(``monkeypatch.setattr(
"void_furnace.models.llamacpp_agentic._default_chat_transport",
fake_transport)``). The transport is a callable POSTing ONE
``/v1/chat/completions`` turn and returning the parsed
``choices[0].message`` dict plus a ``(input_tokens, output_tokens)``
pair. Tests that want to exercise the real OpenAI body/response parse
monkeypatch ``llamacpp_agentic.urllib.request.urlopen`` instead.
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

from void_furnace.models._agentic_tools import (
    _SYSTEM_PROMPT,
    _TOOLS,
    _coerce_args,
    _dispatch_tool,
    _extract_tool_calls_from_content,
    _fmt_args,
    _resolve_max_iters,
    _resolve_temperature,
    _trunc,
)
from void_furnace.models.llamacpp import _DEFAULT_MAX_TOKENS, _resolve_endpoint
from void_furnace.models.protocol import RoleAssignment
from void_furnace.run_dir import RunDir
from void_furnace.types import RoleResult

logger = logging.getLogger(__name__)

# Source tag stamped on every token_usage dict. Both variants start with
# ``"llamacpp"`` so :func:`cost.CostLedger.record` routes through the
# local-model zero-cost branch (``source.startswith(("ollama",
# "llamacpp"))``).
_SOURCE_TOKEN_COUNT: Final[str] = "llamacpp-agentic-token-count"
_SOURCE_UNREPORTED: Final[str] = "llamacpp-agentic-unreported"


# Transport type: a callable that POSTs ONE /v1/chat/completions turn.
# Given the endpoint URL, the model name, the running message list, the
# tool schemas, the temperature, a per-call timeout, and the resolved
# request-body extras (max_tokens + optional num_ctx/batch), it returns
#   (message_dict, input_tokens_this_turn, output_tokens_this_turn).
# ``message_dict`` is the OpenAI ``choices[0].message`` block (``content``
# + optional ``tool_calls``). Tests monkeypatch :data:`_default_chat_transport`
# with a scripted stub so the loop runs with NO live model.
ChatTransport = Callable[
    [str, str, list[dict[str, Any]], list[dict[str, Any]], float, int, dict[str, Any]],
    "tuple[dict[str, Any], int, int]",
]


def _http_chat_transport(
    endpoint: str,
    model: str,
    messages: list[dict[str, Any]],
    tools: list[dict[str, Any]],
    temperature: float,
    timeout_s: int,
    body_extras: dict[str, Any],
) -> tuple[dict[str, Any], int, int]:
    """POST one ``/v1/chat/completions`` turn to a live llama.cpp ``llama-server``.

    Returns ``(message, input_tokens, output_tokens)`` where ``message``
    is the parsed ``choices[0].message`` block and the token counts are
    this turn's ``usage.prompt_tokens`` / ``usage.completion_tokens``
    (0 when absent). Raises :class:`urllib.error.URLError` /
    :class:`TimeoutError` / :class:`json.JSONDecodeError` /
    :class:`RuntimeError` on transport/parse failure -- the loop catches
    these and surfaces a non-zero exit.

    ``body_extras`` carries the OpenAI generation knobs already resolved
    by the adapter (``max_tokens`` always; ``num_ctx`` / ``batch`` when
    ``params`` set them). They are merged at the TOP LEVEL of the request
    body (OpenAI shape -- NOT nested under ``options`` like Ollama).

    Credential-free: the ONLY header is ``Content-Type: application/json``
    (no ``Authorization`` -- local server). This is the production
    transport; tests rebind :data:`_default_chat_transport` to a scripted
    stub so the suite never touches a live model or the network.
    """
    payload: dict[str, Any] = {
        "model": model,
        "stream": False,
        "messages": messages,
        "tools": tools,
        "temperature": temperature,
    }
    # OpenAI knobs (max_tokens + optional num_ctx/batch) at the top level.
    payload.update(body_extras)
    req = urllib.request.Request(
        endpoint,
        data=json.dumps(payload).encode("utf-8"),
        method="POST",
        headers={"Content-Type": "application/json"},
    )
    with urllib.request.urlopen(  # noqa: S310 -- local http://localhost llama-server
        req, timeout=timeout_s
    ) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    if not isinstance(data, dict):
        raise RuntimeError(
            "llama-server /v1/chat/completions response not a JSON object "
            f"(got {type(data).__name__})"
        )
    msg = _message_from_choices(data)
    inp, out = _tokens_from_usage(data)
    return msg, inp, out


def _message_from_choices(data: dict[str, Any]) -> dict[str, Any]:
    """Extract the OpenAI ``choices[0].message`` block as a dict.

    Returns ``{}`` when the path is missing or malformed (a null message,
    an empty ``choices`` array, a non-dict first choice) so the loop sees
    an empty assistant turn and terminates cleanly rather than crashing.
    """
    choices = data.get("choices")
    if not isinstance(choices, list) or not choices:
        return {}
    first = choices[0]
    if not isinstance(first, dict):
        return {}
    message = first.get("message")
    return message if isinstance(message, dict) else {}


def _tokens_from_usage(data: dict[str, Any]) -> tuple[int, int]:
    """Map the OpenAI ``usage`` block to ``(input_tokens, output_tokens)``.

    ``prompt_tokens -> input``, ``completion_tokens -> output``; absent /
    malformed -> 0. ``bool`` is a subclass of ``int`` -- a stray JSON
    ``true``/``false`` in a token field is rejected (not counted as 1/0)
    so it cannot silently skew the cost ledger (mirror of the
    :mod:`llamacpp` single-shot guard).
    """
    usage = data.get("usage")
    if not isinstance(usage, dict):
        return 0, 0
    inp = usage.get("prompt_tokens")
    out = usage.get("completion_tokens")
    inp_int = inp if isinstance(inp, int) and not isinstance(inp, bool) else 0
    out_int = out if isinstance(out, int) and not isinstance(out, bool) else 0
    return inp_int, out_int


# Module-level binding the adapter calls into. Tests monkeypatch this
# attribute to inject a scripted stub; production reads the real
# :func:`_http_chat_transport`. Kept intentionally NOT-Final because
# monkeypatch must be able to rebind it. Mirror of
# :data:`void_furnace.models.ollama_agentic._default_chat_transport`.
_default_chat_transport: ChatTransport = _http_chat_transport


def _resolve_max_tokens(params: Any) -> int:
    """Resolve the generation cap from ``params``.

    Precedence: ``params["max_tokens"]`` > ``params["num_predict"]`` >
    :data:`_DEFAULT_MAX_TOKENS` (8192). A malformed / non-positive value
    falls back to the default so a TOML typo can't disable the cap (the
    Ollama agentic adapter never sent ANY cap -- this is the load-bearing
    fix, feasibility doc Lever 1).
    """
    raw = params.get("max_tokens", params.get("num_predict", _DEFAULT_MAX_TOKENS))
    if isinstance(raw, bool) or not isinstance(raw, int):
        return _DEFAULT_MAX_TOKENS
    return raw if raw > 0 else _DEFAULT_MAX_TOKENS


def _resolve_body_extras(params: Any) -> dict[str, Any]:
    """Assemble the OpenAI request-body extras threaded from ``params``.

    Always includes ``max_tokens`` (see :func:`_resolve_max_tokens`).
    Includes ``num_ctx`` and ``batch`` ONLY when ``params`` supplies a
    valid positive int for them -- for ``llama-server`` these are set at
    SERVER LAUNCH (``--ctx-size`` / ``--batch-size``), so the request
    fields are best-effort and may be ignored by the server; threading
    them is harmless and satisfies the plan's acceptance criterion (the
    params appear in the body). A malformed value is simply dropped (no
    extra field) so a bad TOML int never produces a malformed request.
    """
    extras: dict[str, Any] = {"max_tokens": _resolve_max_tokens(params)}
    for key in ("num_ctx", "batch"):
        raw = params.get(key)
        if isinstance(raw, int) and not isinstance(raw, bool) and raw > 0:
            extras[key] = raw
    return extras


class LlamaCppAgenticAdapter:
    """ModelClient implementation driving an agentic tool-use loop on a
    local llama.cpp ``llama-server`` (the open coder).

    Stateless w.r.t. the iteration -- one cached instance per process
    (see :func:`void_furnace.models.factory.get_client`). Per-call
    routing reads ``assignment.model_id`` (the model name llama-server
    serves) and optional ``assignment.params``:

      - ``max_iters`` (int, default 8): tool-loop iteration cap.
      - ``temperature`` (float, default 0.0): sampling temperature.
      - ``max_tokens`` / ``num_predict`` (int, default 8192): generation
        cap threaded into the OpenAI ``max_tokens`` field.
      - ``num_ctx`` / ``batch`` (int): best-effort request-body fields
        (real control is the server launch flags -- see module docstring).
      - ``host`` (str, default ``127.0.0.1``) + ``port`` (int, default
        ``8080``): assembled into ``http://<host>:<port>/v1/chat/completions``.
      - ``endpoint`` / ``base_url`` (str): a base URL that overrides
        host+port (e.g. a ``llama-swap`` front); the chat-completions
        path is appended unless already present.

    Endpoint resolution reuses :func:`llamacpp._resolve_endpoint` so the
    single-shot and agentic llama.cpp adapters resolve identically.

    Unknown ``params`` keys are accepted and silently ignored so future
    tuning knobs can be added in ``models.toml`` without churning the
    Protocol.
    """

    # NOTE: declared as ``str`` (not ``Final[str]``) so it satisfies the
    # :class:`ModelClient` Protocol's settable-attribute contract --
    # mirror of :class:`OllamaAgenticAdapter.provider`.
    provider: str = "llamacpp_agentic"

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
        ``prompt``; on each iteration POST one ``/v1/chat/completions``
        turn via :data:`_default_chat_transport` (the test seam); append
        the assistant turn; if it carried ``tool_calls`` (structured or
        recovered-from-text) execute each tool inside ``cwd`` and append a
        ``{"role":"tool", "tool_call_id": ..., ...}`` result for each;
        stop when the model returns no tool calls (done) or the
        ``max_iters`` cap is hit.

        ``claude_bin`` is Anthropic-CLI-specific; accepted-and-IGNORED per
        the :class:`ModelClient` Protocol. ``cwd`` IS used (it is the tool
        working directory).

        Returns:
            :class:`RoleResult` with:
              - ``stdout`` = the full loop transcript.
              - ``stderr`` = empty on a completed loop; the error message
                on a transport/parse failure.
              - ``exit_code`` = 0 on a completed loop; non-zero on error.
              - ``duration_s`` = wall-clock across all turns + tool calls.
              - ``token_usage`` = ``prompt_tokens`` summed -> input,
                ``completion_tokens`` summed -> output, ``cache_read_tokens
                =0``, ``source="llamacpp-agentic-token-count"`` when any
                tokens were reported else ``"llamacpp-agentic-unreported"``
                (both start with ``"llamacpp"`` so cost pins usd=0).
              - ``killed`` = False always (a ``run_bash`` timeout fires a
                process-tree kill internally but surfaces as a tool-result
                error string, not ``killed=True``).
        """
        # claude_bin is Anthropic-specific; explicit ignore for grep
        # discovery + Protocol-tolerance regression check.
        _ = claude_bin  # noqa: F841 -- Protocol-required kwarg, unused by this adapter

        endpoint = _resolve_endpoint(assignment.params)
        max_iters = _resolve_max_iters(assignment.params)
        temperature = _resolve_temperature(assignment.params)
        body_extras = _resolve_body_extras(assignment.params)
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
                    temperature,
                    timeout_s,
                    body_extras,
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
                stderr = (
                    f"llamacpp_agentic transport failed on turn {i}: {type(exc).__name__}: {exc}"
                )
                transcript.append(stderr)
                logger.warning(
                    json.dumps(
                        {
                            "event": "models.llamacpp_agentic.transport_failed",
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

            # Lenient recovery: the llama.cpp tool-call parser is reported
            # flaky on Qwen3.x-35B (text-before-/instead-of structured
            # tool_calls). When the turn carries NO structured tool_calls but
            # the content BEGINS with a tool-call JSON blob, recover it so a
            # diff actually lands (the Phase OSS Step 13 ``coder.no_diff``
            # shape). Recovered calls have no OpenAI ``id``; we synthesize a
            # stable one below so the tool_call_id linkage stays consistent.
            recovered_from_text = False
            if not tool_calls and content:
                recovered = _extract_tool_calls_from_content(str(content))
                if recovered:
                    tool_calls = recovered
                    recovered_from_text = True

            # Normalize ids BEFORE appending the assistant turn: guarantee every
            # tool call carries a stable OpenAI ``id`` AND that the assistant
            # turn declares those SAME ids, so each ``role:tool`` result's
            # ``tool_call_id`` references a call the assistant turn actually made
            # (the OpenAI linkage invariant). A recovered-from-text call (which
            # never has an id) OR an off-spec structured call missing one gets a
            # synthesized id here -- back-filled into the assistant turn, not
            # only the result, so the two sides can never diverge.
            if tool_calls:
                id_prefix = "call_recovered" if recovered_from_text else "call"
                normalized_calls: list[dict[str, Any]] = []
                for idx, tc in enumerate(tool_calls):
                    tc_dict = dict(tc) if isinstance(tc, dict) else {}
                    raw_id = tc_dict.get("id")
                    tc_dict["id"] = (
                        raw_id if isinstance(raw_id, str) and raw_id else f"{id_prefix}_{i}_{idx}"
                    )
                    # OpenAI requires every assistant ``tool_calls`` entry to
                    # declare ``type: "function"``. Structured calls from
                    # llama-server already carry it; recovered-from-text calls do
                    # NOT -- without this the NEXT turn re-sends this assistant
                    # message to llama-server's strict ``/v1/chat/completions``
                    # parser missing a required field (a 400 on the recovery
                    # path, which is exactly when the model is already
                    # struggling). ``setdefault`` preserves any pre-existing type.
                    tc_dict.setdefault("type", "function")
                    normalized_calls.append(tc_dict)
                tool_calls = normalized_calls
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
                            "event": "models.llamacpp_agentic.recovered_text_tool_calls",
                            "role": role,
                            "model_id": assignment.model_id,
                            "turn": i,
                            "count": len(tool_calls),
                        }
                    )
                )

            # Append the assistant turn (carrying tool_calls + ids, if any)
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
                # ``id`` is guaranteed present AND matching the assistant turn's
                # tool_calls entry by the normalization above, so the tool
                # result links cleanly (OpenAI linkage invariant).
                call_id = str(tc.get("id", "")) if isinstance(tc, dict) else ""
                transcript.append(f"\n-> TOOL CALL [{call_id}]: {name}({_fmt_args(args)})")
                result = _dispatch_tool(cwd, name, args, timeout_s)
                transcript.append(f"<- TOOL RESULT:\n{_trunc(result, 1500)}")
                messages.append({"role": "tool", "tool_call_id": call_id, "content": result})
        else:
            # Loop fell through without `break` -> the max_iters cap was hit.
            transcript.append(f"(max_iters={max_iters} reached -> loop terminated)")

        duration_s = time.monotonic() - started
        stdout = "\n".join(transcript)

        source = _SOURCE_TOKEN_COUNT if any_tokens_reported else _SOURCE_UNREPORTED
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
                    "models.llamacpp_agentic.transcript_write_failed",
                    extra={"role": role, "run_id": run_dir.run_id, "error": str(exc)},
                )
            try:
                run_dir.update_exit_codes({role: exit_code})
            except OSError as exc:
                logger.warning(
                    "models.llamacpp_agentic.exit_codes_write_failed",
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
