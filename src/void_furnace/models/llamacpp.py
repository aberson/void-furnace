"""LlamaCppAdapter -- ModelClient for a LOCAL llama.cpp ``llama-server``.

This is the single-shot (non-agentic) adapter for the open-model loop's
non-coder roles (triage, validator, retro, replay). It talks to a LOCAL
``llama-server`` (the mainline ggml-org/llama.cpp binary, started by a
later Phase OMR step) at its OpenAI-compatible chat-completions endpoint.

KDD-11 (credential posture): like the ollama adapters it is
**credential-free** -- the server runs on ``localhost`` with no API key. The only request header is
``Content-Type: application/json``. There is NO ``Authorization`` header,
NO ``OPENROUTER_API_KEY`` (or any other) env read, and NO auth-error
class. This is the structural difference from :mod:`openrouter` (whose
HTTPS+Bearer surface this module generalizes); everything else --
bounded retry, defensive response parsing, OpenAI ``usage`` token
mapping, run-dir persistence, the full try/except failure-to-RoleResult
mapping -- is carried over.

Wire surface (OpenAI-compatible, llama.cpp ``llama-server``):

  POST http://<host>:<port>/v1/chat/completions
  Content-Type: application/json

  Request body:
    {
      "model": "<model_id>",
      "messages": [{"role": "user", "content": "<prompt>"}],
      "temperature": 0.0,
      "max_tokens": 8192
    }

  Response body (OpenAI-shaped):
    {
      "id": "...", "model": "...",
      "choices": [{"message": {"content": "<text>"}, ...}],
      "usage": {"prompt_tokens": N, "completion_tokens": M, "total_tokens": K}
    }

llama-server returns structured ``tool_calls`` only when launched with
``--jinja`` (a runtime concern handled in the lifecycle/launch step).
THIS single-shot adapter only ever reads the text ``content`` field --
tool-call handling is the agentic adapter's concern (Phase OMR Step 4).

Endpoint resolution: the URL is ``http://<host>:<port>/v1/chat/
completions``. ``host`` (default ``127.0.0.1``) and ``port`` (default
``8080``) come from ``assignment.params``. A single ``endpoint`` (or
``base_url``) param overrides host+port entirely when the operator
points the adapter at a pre-built URL (e.g. a ``llama-swap`` front).
It is ``http://`` (not HTTPS) because the server is local -- the
``# noqa: S310`` on ``urlopen`` is retained for that reason (localhost,
no TLS).

KDD-13 subprocess discipline: this adapter does NOT spawn a subprocess.
HTTP via stdlib ``urllib.request`` (no third-party HTTP lib -- the
project deliberately avoids dependencies). Test injection: monkeypatch
``llamacpp.urllib.request.urlopen``.

Cost: ``source="llamacpp"`` is stamped on every ``token_usage`` dict so
:func:`cost.CostLedger.record` pins ``usd_signal`` to ``0.0`` (the
local-model zero-cost branch matches ``source.startswith("llamacpp")``).

Retry policy: manual loop with a cumulative deadline so the total
wall-clock for all attempts (including backoff) is capped by the
caller's ``timeout_s``. Up to 3 attempts with exponential backoff
(1s, 2s, 4s, capped at 10s). Retries fire on:
  - ``HTTPError`` with code 408, 425, 429 (rate-shape) or 5xx (server error)
  - ``URLError`` (connection refused -- e.g. llama-server not up yet, ...)
  - ``TimeoutError`` (socket timeout)

Non-retried failures (surfaced immediately as a non-zero RoleResult):
  - ``HTTPError`` with 4xx other than 408/425/429 (bad request, ...)
"""

from __future__ import annotations

import json
import logging
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Final, cast

from void_furnace.models.protocol import RoleAssignment
from void_furnace.run_dir import RunDir
from void_furnace.types import RoleResult

logger = logging.getLogger(__name__)

# Local llama-server defaults. The mainline ``llama-server`` binds
# ``127.0.0.1:8080`` by default; both are overridable via
# ``assignment.params`` (``host`` / ``port``) or a single ``endpoint`` /
# ``base_url`` param.
_DEFAULT_HOST: Final[str] = "127.0.0.1"
_DEFAULT_PORT: Final[int] = 8080

# The OpenAI-compatible chat-completions path appended to the resolved
# host:port (or the operator-supplied base URL).
_CHAT_COMPLETIONS_PATH: Final[str] = "/v1/chat/completions"

# Source tag stamped on every token_usage dict. Must start with
# ``"llamacpp"`` so :func:`cost.CostLedger.record` routes through the
# local-model zero-cost branch (``source.startswith(("ollama",
# "llamacpp"))``).
_SOURCE_TAG: Final[str] = "llamacpp"

# Defaults when ``assignment.params`` omits these knobs -- identical to
# the openrouter adapter's posture: ``temperature=0.0`` matches the
# substrate's deterministic-by-default stance; ``max_tokens=8192`` is
# generous enough for the longest verdict/retro responses without a
# single runaway call exhausting the budget gate.
_DEFAULT_TEMPERATURE: Final[float] = 0.0
_DEFAULT_MAX_TOKENS: Final[int] = 8192


def _is_retryable_http_error(exc: BaseException) -> bool:
    """Return True iff ``exc`` is a transient failure worth retrying.

    Retry shape:
      - :class:`urllib.error.HTTPError` with ``code`` in {408, 425, 429}
        (request-timeout / too-early / rate-limit) or [500, 600) (server)
      - :class:`urllib.error.URLError` (any -- connection refused while
        llama-server is starting, socket reset, ...)
      - :class:`TimeoutError` (socket timeout surfaced by ``urlopen``)

    Non-retryable (returns False):
      - :class:`urllib.error.HTTPError` with 4xx other than 408/425/429
      - anything else
    """
    if isinstance(exc, urllib.error.HTTPError):
        # HTTPError is a subclass of URLError; check it FIRST so the
        # 4xx-except-rate-shape path is not swallowed by the broad URLError clause.
        if exc.code in (408, 425, 429):
            return True
        if 500 <= exc.code < 600:
            return True
        return False
    if isinstance(exc, urllib.error.URLError):
        return True
    if isinstance(exc, TimeoutError):
        return True
    return False


def _resolve_endpoint(params: Any) -> str:
    """Resolve the full chat-completions URL from ``assignment.params``.

    Precedence:
      1. ``endpoint`` / ``base_url`` (a pre-built base URL) -- the chat-
         completions path is appended unless the operator already
         supplied the full ``/v1/chat/completions`` path.
      2. ``host`` (default ``127.0.0.1``) + ``port`` (default ``8080``)
         assembled into ``http://<host>:<port>/v1/chat/completions``.

    The base-URL form lets the operator front the server with
    ``llama-swap`` (one OpenAI endpoint for many models) without the
    adapter needing to know the swap topology.
    """
    base_raw = params.get("endpoint", params.get("base_url"))
    if isinstance(base_raw, str) and base_raw.strip():
        base = base_raw.strip().rstrip("/")
        # If the operator already pointed at the chat-completions path,
        # don't double-append it.
        if base.endswith(_CHAT_COMPLETIONS_PATH):
            return base
        return f"{base}{_CHAT_COMPLETIONS_PATH}"
    host_raw = params.get("host", _DEFAULT_HOST)
    host = str(host_raw).strip() or _DEFAULT_HOST
    port_raw = params.get("port", _DEFAULT_PORT)
    try:
        port = int(port_raw)
    except (TypeError, ValueError):
        port = _DEFAULT_PORT
    return f"http://{host}:{port}{_CHAT_COMPLETIONS_PATH}"


def _build_request(
    *,
    url: str,
    model_id: str,
    prompt: str,
    temperature: float,
    max_tokens: int,
) -> urllib.request.Request:
    """Assemble the ``urllib.request.Request`` for a single chat-completion call.

    Factored out of :meth:`LlamaCppAdapter.invoke` so tests can inspect
    the wire shape (headers + body) without monkey-patching urlopen.
    Per-call timeout is applied by the urlopen caller, not encoded in
    the Request object.

    Credential-free: the ONLY header is ``Content-Type: application/
    json``. There is no ``Authorization`` header (local server, no API
    key).
    """
    body_obj: dict[str, Any] = {
        "model": model_id,
        "messages": [{"role": "user", "content": prompt}],
        "temperature": temperature,
        "max_tokens": max_tokens,
    }
    body = json.dumps(body_obj).encode("utf-8")
    return urllib.request.Request(
        url,
        data=body,
        method="POST",
        headers={
            "Content-Type": "application/json",
        },
    )


def _extract_response_text(payload: dict[str, Any]) -> str:
    """Extract ``choices[0].message.content`` from a parsed response.

    Returns empty string when the path is missing or malformed -- the
    caller surfaces an empty stdout (the workflow's verdict parser will
    route via reject-bias).
    """
    choices = payload.get("choices")
    if not isinstance(choices, list) or not choices:
        return ""
    first = choices[0]
    if not isinstance(first, dict):
        return ""
    message = first.get("message")
    if not isinstance(message, dict):
        return ""
    content = message.get("content")
    if not isinstance(content, str):
        return ""
    return content


def _usage_from_payload(payload: dict[str, Any]) -> dict[str, int | str]:
    """Map llama-server's OpenAI-shaped ``usage`` block onto TokenUsage.

    llama-server is OpenAI-compatible and emits ``{"prompt_tokens": N,
    "completion_tokens": M, "total_tokens": K}``; void_furnace's
    :class:`RoleResult.token_usage` expects ``{"input_tokens",
    "output_tokens", "cache_read_tokens", "source"}``. Map
    ``prompt_tokens -> input_tokens``, ``completion_tokens ->
    output_tokens``. There is no cache-read count; default to 0.
    ``source="llamacpp"`` so :func:`cost.CostLedger.record` pins
    ``usd_signal`` to 0.0 (local-model zero-cost branch).

    Defensive: bools are subclasses of int. Reject ``True``/``False``
    silently becoming 1/0 in the cost ledger -- mirror the same guard
    :func:`subprocess_runner._usage_from_obj` applies to the claude
    envelope.
    """
    usage = payload.get("usage")
    if not isinstance(usage, dict):
        return {
            "input_tokens": 0,
            "output_tokens": 0,
            "cache_read_tokens": 0,
            "source": _SOURCE_TAG,
        }
    inp = usage.get("prompt_tokens")
    out = usage.get("completion_tokens")
    inp_int = inp if isinstance(inp, int) and not isinstance(inp, bool) else 0
    out_int = out if isinstance(out, int) and not isinstance(out, bool) else 0
    return {
        "input_tokens": inp_int,
        "output_tokens": out_int,
        "cache_read_tokens": 0,
        "source": _SOURCE_TAG,
    }


_MAX_ATTEMPTS: Final[int] = 3
_BACKOFF_CAP_S: Final[int] = 10


def _post_with_retry(req: urllib.request.Request, timeout_s: int) -> dict[str, Any]:
    """POST ``req`` and parse the JSON response body, with bounded retries.

    Up to :data:`_MAX_ATTEMPTS` (3) attempts. Retries fire on
    retry-shape errors (see :func:`_is_retryable_http_error`); 4xx
    other than 408/425/429 raises immediately (no retry).

    The cumulative wall-clock for all attempts (including backoff +
    per-attempt urlopen timeout) is capped by the caller's
    ``timeout_s``. Per-attempt urlopen timeout shrinks as the deadline
    is consumed so the LAST attempt cannot blow past the budget.

    Returns the parsed JSON body on success. The response is read fully
    inside the ``with`` block so the connection is released before
    parsing.

    Raises the last observed exception when the budget is exhausted
    without a successful response.
    """
    deadline = time.monotonic() + timeout_s
    last_exc: Exception | None = None
    for attempt in range(_MAX_ATTEMPTS):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            if last_exc is not None:
                raise last_exc
            raise TimeoutError(f"llamacpp retry budget exhausted after {attempt} attempts")
        per_attempt_timeout = max(1, int(remaining))
        try:
            with urllib.request.urlopen(  # noqa: S310 -- local http://localhost endpoint
                req, timeout=per_attempt_timeout
            ) as resp:
                body = resp.read()
            parsed = json.loads(body)
            if not isinstance(parsed, dict):
                # Defensive: a JSON-array or scalar response is malformed for
                # the chat-completions endpoint. Surface as a runtime error so
                # the workflow routes via reject-bias rather than silently
                # producing an empty RoleResult.
                raise RuntimeError(
                    f"llama-server response not a JSON object (got {type(parsed).__name__})"
                )
            return cast(dict[str, Any], parsed)
        except (urllib.error.HTTPError, urllib.error.URLError, TimeoutError) as exc:
            last_exc = exc
            if not _is_retryable_http_error(exc):
                raise
            # Don't sleep after the final attempt -- next iteration will
            # exit on the attempt-count or deadline guard.
            if attempt >= _MAX_ATTEMPTS - 1:
                continue
            backoff = min(_BACKOFF_CAP_S, 2**attempt)
            now = time.monotonic()
            sleep_for = min(backoff, max(0.0, deadline - now))
            if sleep_for > 0:
                time.sleep(sleep_for)
    if last_exc is not None:
        raise last_exc
    # Unreachable in practice -- loop either returns or raises.
    raise RuntimeError("llamacpp retry loop exited without result")  # pragma: no cover


class LlamaCppAdapter:
    """ModelClient implementation against a local llama.cpp ``llama-server``."""

    # NOTE: mirrors :class:`OpenRouterAdapter.provider` -- declared as
    # ``str`` (not ``Final[str]``) so it satisfies the
    # :class:`ModelClient` Protocol's settable-attribute contract.
    provider: str = "llamacpp"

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
        """Invoke llama-server's chat-completions API; return a :class:`RoleResult`.

        ``claude_bin`` is on the :class:`ModelClient` Protocol because
        :class:`AnthropicCliAdapter` needs it; this adapter accepts and
        IGNORES it per the Protocol contract.

        ``cwd`` is also unused -- the HTTP call has no working-directory
        concept. Accepted to match the Protocol signature.

        ``run_dir`` is optional. When passed, the response text is
        persisted as ``transcripts/<role>.log`` and the synthesized exit
        code lands in ``exit_codes.json``. Best-effort: filesystem errors
        are logged and swallowed so the role result reaches the caller.

        Param resolution (in precedence order):
          1. ``assignment.params["temperature"]`` / ``["max_tokens"]``
          2. :data:`_DEFAULT_TEMPERATURE` (0.0) /
             :data:`_DEFAULT_MAX_TOKENS` (8192)

          Endpoint: ``assignment.params["endpoint"]`` /
          ``["base_url"]`` (full base URL), else ``["host"]`` +
          ``["port"]`` (default ``127.0.0.1:8080``).

        Returns:
            :class:`RoleResult` with:
              - ``stdout`` = the model's response text
                (``choices[0].message.content``)
              - ``stderr`` = empty on success; populated on failure
              - ``exit_code`` = 0 on success, non-zero on failure
              - ``duration_s`` = wall-clock incl. retry attempts + backoff
              - ``token_usage`` = mapped from llama-server's ``usage``
                block with ``source="llamacpp"``
              - ``killed`` = False (HTTP adapter has no kill chain)
        """
        # Acknowledge protocol-required kwargs the HTTP adapter doesn't use,
        # so static-analysis (and grep auditors) can see we considered them.
        _ = claude_bin  # noqa: F841 -- Protocol-required kwarg, unused by HTTP adapter
        _ = cwd  # noqa: F841 -- Protocol-required kwarg, unused by HTTP adapter

        started = time.monotonic()
        stderr = ""
        exit_code = 0
        stdout = ""
        token_usage: dict[str, int | str] = {
            "input_tokens": 0,
            "output_tokens": 0,
            "cache_read_tokens": 0,
            "source": _SOURCE_TAG,
        }
        try:
            url = _resolve_endpoint(assignment.params)
            temperature = float(assignment.params.get("temperature", _DEFAULT_TEMPERATURE))
            max_tokens = int(assignment.params.get("max_tokens", _DEFAULT_MAX_TOKENS))

            req = _build_request(
                url=url,
                model_id=assignment.model_id,
                prompt=prompt,
                temperature=temperature,
                max_tokens=max_tokens,
            )
            payload = _post_with_retry(req, timeout_s)
            stdout = _extract_response_text(payload)
            token_usage = _usage_from_payload(payload)
            if not stdout:
                # Empty choices array (or content stripped) -- treat as a
                # soft failure so the operator sees a clear signal in the
                # workflow's reject path rather than an opaque empty stdout.
                exit_code = 1
                stderr = "llama-server returned empty choices"
        except urllib.error.HTTPError as exc:
            # Non-retryable HTTP error (4xx other than 408/425/429) OR
            # the retry budget exhausted on a retryable code. Surface to
            # caller with a non-zero exit code so the workflow routes via
            # reject-bias.
            exit_code = 1
            stderr = f"llama-server HTTPError {exc.code}: {exc.reason}"
            logger.warning(
                json.dumps(
                    {
                        "event": "models.llamacpp.http_error",
                        "role": role,
                        "model_id": assignment.model_id,
                        "code": exc.code,
                        "reason": str(exc.reason),
                    }
                )
            )
        except (
            urllib.error.URLError,
            TimeoutError,
            json.JSONDecodeError,
            UnicodeDecodeError,
            RuntimeError,
            ValueError,
        ) as exc:
            # Catch-all for the remaining failure shapes that would
            # otherwise crash the factory tick:
            #   - URLError / TimeoutError -- network after retry budget
            #     (e.g. llama-server down / not started yet)
            #   - JSONDecodeError / UnicodeDecodeError -- garbage bytes
            #   - RuntimeError -- non-object JSON body (raised in _post_with_retry)
            #   - ValueError -- malformed param (e.g. non-numeric max_tokens)
            exit_code = 1
            stderr = f"llamacpp invoke failed: {type(exc).__name__}: {exc}"
            logger.warning(
                json.dumps(
                    {
                        "event": "models.llamacpp.invoke_failed",
                        "role": role,
                        "model_id": assignment.model_id,
                        "error_type": type(exc).__name__,
                        "error": str(exc),
                    }
                )
            )
        duration_s = time.monotonic() - started

        if run_dir is not None:
            try:
                run_dir.write_transcript(role, stdout, stderr)
            except OSError as exc:
                logger.warning(
                    "models.llamacpp.transcript_write_failed",
                    extra={"role": role, "run_id": run_dir.run_id, "error": str(exc)},
                )
            try:
                run_dir.update_exit_codes({role: exit_code})
            except OSError as exc:
                logger.warning(
                    "models.llamacpp.exit_codes_write_failed",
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
