"""OpenRouterAdapter -- ModelClient for OpenRouter's chat-completions API.

OpenRouter is a single HTTPS API that routes to N upstream model providers.
Phase M uses it for Llama 4 (Maverick/Scout), Kimi K2, GLM-4.6, and any other
model OpenRouter aggregates. One adapter, many models -- ``model_id`` in
``RoleAssignment`` is the provider-prefixed slug expected by the OpenRouter
API (e.g. ``meta-llama/llama-4-maverick``, ``moonshotai/kimi-k2``,
``zhipu-ai/glm-4.6``).

Wire surface (OpenAI-compatible, 2026-05-27):

  POST https://openrouter.ai/api/v1/chat/completions
  Authorization: Bearer ${OPENROUTER_API_KEY}
  Content-Type: application/json
  HTTP-Referer: https://github.com/aberson    -- required by OpenRouter TOS
  X-Title: void_furnace                       -- recommended for attribution

  Request body:
    {
      "model": "meta-llama/llama-4-maverick",
      "messages": [{"role": "user", "content": "<prompt>"}],
      "temperature": 0.0,
      "max_tokens": 8192
    }

  Response body:
    {
      "id": "...", "model": "...",
      "choices": [{"message": {"content": "<text>"}, ...}],
      "usage": {"prompt_tokens": N, "completion_tokens": M, "total_tokens": K}
    }

KDD-11 OAuth-wins: this adapter NEVER reads ``CLAUDE_CODE_OAUTH_TOKEN``
or ``ANTHROPIC_API_KEY``. It reads ONLY ``OPENROUTER_API_KEY`` from the
process env (loaded by systemd's ``EnvironmentFile=/etc/void_furnace/
secrets.env``). The api_key may be passed to ``__init__`` for tests; in
production the adapter is constructed via ``factory.get_client()`` with
no kwargs and resolves the env var lazily at ``invoke()`` time.

KDD-13 subprocess discipline: this adapter does NOT spawn a subprocess.
HTTPS via stdlib ``urllib.request`` (no third-party HTTP lib -- the
project deliberately avoids dependencies). Test injection: monkeypatch
``urllib.request.urlopen``.

R12: HTTP-Referer is required by OpenRouter TOS. It is hardcoded as
``https://github.com/aberson`` on every request; operator override is
not provided. ``X-Title: void_furnace`` is also sent for usage attribution
in the OpenRouter dashboard.

Retry policy: manual loop with a cumulative deadline so the total
wall-clock for all attempts (including backoff) is capped by the
caller's ``timeout_s``. Up to 3 attempts with exponential backoff
(1s, 2s, 4s, capped at 10s). Retries fire on:
  - ``HTTPError`` with code 408, 425, 429 (rate-shape) or 5xx (server error)
  - ``URLError`` (connection refused, DNS failure, ...)
  - ``TimeoutError`` (socket timeout)

Non-retried failures (raised immediately):
  - ``HTTPError`` with 4xx other than 408/425/429 (auth, bad request, ...)
  - ``OpenRouterAuthError`` (config error, surfaced before any HTTP call)
"""

from __future__ import annotations

import json
import logging
import os
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Final, cast

from void_furnace.models.protocol import RoleAssignment
from void_furnace.run_dir import RunDir
from void_furnace.types import RoleResult

logger = logging.getLogger(__name__)

# OpenRouter's OpenAI-compatible chat-completions endpoint.
_API_URL: Final[str] = "https://openrouter.ai/api/v1/chat/completions"

# Defaults when ``assignment.params`` omits these knobs. ``temperature=0.0``
# matches the V1 substrate's deterministic-by-default posture; ``max_tokens=
# 8192`` is generous enough for the longest verdict/coder responses observed
# in iter-2 without being so large that a single runaway call exhausts the
# budget gate.
_DEFAULT_TEMPERATURE: Final[float] = 0.0
_DEFAULT_MAX_TOKENS: Final[int] = 8192

# Env var holding the API key. Per KDD-11 this is the ONLY env var this
# adapter reads -- it MUST NOT fall back to CLAUDE_CODE_OAUTH_TOKEN or
# ANTHROPIC_API_KEY even if OPENROUTER_API_KEY is unset.
_API_KEY_ENV: Final[str] = "OPENROUTER_API_KEY"

# R12: OpenRouter TOS requires the HTTP-Referer header. Hardcoded so a
# missing operator config can never silently strip it. X-Title is
# OpenRouter's recommended attribution header for the usage dashboard.
_HTTP_REFERER: Final[str] = "https://github.com/aberson"
_X_TITLE: Final[str] = "void_furnace"


class OpenRouterAuthError(RuntimeError):
    """Raised at ``invoke()`` time when ``OPENROUTER_API_KEY`` is unset/empty.

    Surfaced as a non-retryable error: the HTTPS call never fires, so
    there is no transient-vs-permanent ambiguity. Callers (workflows)
    get an immediate failure with a clear remediation pointer rather
    than a 401 from the server after 3 retries.
    """


def _is_retryable_http_error(exc: BaseException) -> bool:
    """Return True iff ``exc`` is a transient failure worth retrying.

    Retry shape:
      - :class:`urllib.error.HTTPError` with ``code`` in {408, 425, 429}
        (request-timeout / too-early / rate-limit) or [500, 600) (server)
      - :class:`urllib.error.URLError` (any -- connection refused, DNS,
        TLS handshake, ...)
      - :class:`TimeoutError` (socket timeout surfaced by ``urlopen``)

    Non-retryable (returns False):
      - :class:`urllib.error.HTTPError` with 4xx other than 408/425/429
      - :class:`OpenRouterAuthError` (raised before any HTTP call)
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


def _build_request(
    *,
    api_key: str,
    model_id: str,
    prompt: str,
    temperature: float,
    max_tokens: int,
) -> urllib.request.Request:
    """Assemble the ``urllib.request.Request`` for a single chat-completion call.

    Factored out of :meth:`OpenRouterAdapter.invoke` so tests can inspect
    the wire shape (headers + body) without monkey-patching urlopen.
    Per-call timeout is applied by the urlopen caller, not encoded in
    the Request object.

    R12: ``HTTP-Referer`` is set on every request (OpenRouter TOS) and
    ``X-Title`` is set for usage-dashboard attribution.
    """
    body_obj: dict[str, Any] = {
        "model": model_id,
        "messages": [{"role": "user", "content": prompt}],
        "temperature": temperature,
        "max_tokens": max_tokens,
    }
    body = json.dumps(body_obj).encode("utf-8")
    return urllib.request.Request(
        _API_URL,
        data=body,
        method="POST",
        headers={
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
            "HTTP-Referer": _HTTP_REFERER,
            "X-Title": _X_TITLE,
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
    """Map OpenRouter's ``usage`` block onto the void_furnace TokenUsage shape.

    OpenRouter is OpenAI-compatible and emits ``{"prompt_tokens": N,
    "completion_tokens": M, "total_tokens": K}``; void_furnace's
    :class:`RoleResult.token_usage` expects ``{"input_tokens",
    "output_tokens", "cache_read_tokens", "source"}``. Map
    ``prompt_tokens -> input_tokens``, ``completion_tokens ->
    output_tokens``. OpenRouter does not surface a cache-read count
    today; default to 0. ``source="openrouter"`` so
    :func:`cost.synth_usd_signal` routes to the right rate-card row.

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
            "source": "openrouter",
        }
    inp = usage.get("prompt_tokens")
    out = usage.get("completion_tokens")
    inp_int = inp if isinstance(inp, int) and not isinstance(inp, bool) else 0
    out_int = out if isinstance(out, int) and not isinstance(out, bool) else 0
    return {
        "input_tokens": inp_int,
        "output_tokens": out_int,
        "cache_read_tokens": 0,
        "source": "openrouter",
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
    parsing -- relevant under retry pressure where dangling connections
    would compound the rate-limit problem.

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
            raise TimeoutError(f"openrouter retry budget exhausted after {attempt} attempts")
        per_attempt_timeout = max(1, int(remaining))
        try:
            with urllib.request.urlopen(  # noqa: S310 -- HTTPS endpoint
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
                    f"OpenRouter response not a JSON object (got {type(parsed).__name__})"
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
    raise RuntimeError("openrouter retry loop exited without result")  # pragma: no cover


class OpenRouterAdapter:
    """ModelClient implementation against OpenRouter's chat-completions API."""

    # NOTE: mirrors :class:`AnthropicCliAdapter.provider` -- declared as
    # ``str`` (not ``Final[str]``) so it satisfies the
    # :class:`ModelClient` Protocol's settable-attribute contract.
    provider: str = "openrouter"

    def __init__(self, *, api_key: str | None = None) -> None:
        """Construct the adapter. ``api_key`` is optional at construction
        time -- when ``None`` (the production path), the key is resolved
        lazily at :meth:`invoke` time from the ``OPENROUTER_API_KEY``
        env var. Tests pass an explicit key to avoid env-var setup.

        The key is NOT validated here -- a missing/empty env var raises
        :class:`OpenRouterAuthError` at invoke() time, NOT at
        construction. This mirrors :class:`AnthropicCliAdapter`'s lazy
        claude-binary resolution and means a mis-configured factory
        does not crash at import time.
        """
        self._api_key: str | None = api_key

    def _resolve_api_key(self) -> str:
        """Return the API key, resolving in precedence order:
        ``self._api_key`` (from ``__init__``) > ``OPENROUTER_API_KEY`` env.

        Both sources are normalized via ``.strip()`` to defend against
        trailing whitespace / CRLF introduced by paste-editing
        ``/etc/void_furnace/secrets.env`` (a stray ``\\r`` in the
        Bearer header value otherwise crashes ``urllib`` with
        ``ValueError("Invalid header value")``).

        Raises :class:`OpenRouterAuthError` if neither source yields a
        non-empty post-strip value. The error message names the env
        var so the operator can fix without grepping source.
        """
        if self._api_key is not None:
            ctor_key = self._api_key.strip()
            if ctor_key:
                return ctor_key
        env_raw = os.environ.get(_API_KEY_ENV) or ""
        env_value = env_raw.strip()
        if not env_value:
            raise OpenRouterAuthError(
                f"{_API_KEY_ENV} env var not set (or empty); "
                f"see runbook § 'Multi-model setup' for the install procedure"
            )
        return env_value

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
        """Invoke OpenRouter's chat-completions API and return a :class:`RoleResult`.

        ``claude_bin`` is on the :class:`ModelClient` Protocol because
        :class:`AnthropicCliAdapter` needs it; this adapter accepts and
        IGNORES it per the Protocol contract (iter-2 H2 fix).

        ``cwd`` is also unused -- the HTTPS call has no working-directory
        concept. Accepted to match the Protocol signature.

        ``run_dir`` is optional. When passed, the response text is
        persisted as ``transcripts/<role>.log`` and the synthesized exit
        code lands in ``exit_codes.json``. Best-effort: filesystem errors
        are logged and swallowed so the role result reaches the caller.

        Param resolution (in precedence order):
          1. ``assignment.params["temperature"]`` / ``["max_tokens"]``
          2. :data:`_DEFAULT_TEMPERATURE` (0.0) /
             :data:`_DEFAULT_MAX_TOKENS` (8192)

        Returns:
            :class:`RoleResult` with:
              - ``stdout`` = the model's response text
                (``choices[0].message.content``)
              - ``stderr`` = empty on success; populated with the error
                message on a non-retryable failure
              - ``exit_code`` = 0 on success, non-zero on failure
              - ``duration_s`` = wall-clock from request-start through the
                final response (includes retry attempts + backoff)
              - ``token_usage`` = mapped from OpenRouter's ``usage`` block
                with ``source="openrouter"``
              - ``killed`` = False (HTTPS adapter has no kill chain)

        Raises:
            :class:`OpenRouterAuthError`: ``OPENROUTER_API_KEY`` is unset.
              Raised BEFORE any HTTP call so transient/permanent
              ambiguity is impossible.
        """
        # Acknowledge protocol-required kwargs the HTTPS adapter doesn't use,
        # so static-analysis (and grep auditors) can see we considered them.
        _ = claude_bin  # noqa: F841 -- Protocol-required kwarg, unused by HTTPS adapter
        _ = cwd  # noqa: F841 -- Protocol-required kwarg, unused by HTTPS adapter

        started = time.monotonic()
        stderr = ""
        exit_code = 0
        stdout = ""
        token_usage: dict[str, int | str] = {
            "input_tokens": 0,
            "output_tokens": 0,
            "cache_read_tokens": 0,
            "source": "openrouter",
        }
        try:
            api_key = self._resolve_api_key()
            temperature = float(assignment.params.get("temperature", _DEFAULT_TEMPERATURE))
            max_tokens = int(assignment.params.get("max_tokens", _DEFAULT_MAX_TOKENS))

            req = _build_request(
                api_key=api_key,
                model_id=assignment.model_id,
                prompt=prompt,
                temperature=temperature,
                max_tokens=max_tokens,
            )
            payload = _post_with_retry(req, timeout_s)
            stdout = _extract_response_text(payload)
            token_usage = _usage_from_payload(payload)
            if not stdout:
                # Empty choices array (or content stripped by a server-side
                # safety filter / upstream-provider rejection) -- treat as a
                # soft failure so the operator sees a clear signal in the
                # workflow's reject path rather than an opaque empty stdout.
                exit_code = 1
                stderr = "OpenRouter returned empty choices (possible content filter)"
        except OpenRouterAuthError:
            # Pre-flight config error -- surface immediately so the
            # workflow gets a clean OpenRouterAuthError, no transcript
            # written, no retry ambiguity.
            raise
        except urllib.error.HTTPError as exc:
            # Non-retryable HTTP error (4xx other than 408/425/429) OR
            # the retry budget exhausted on a retryable code. Surface to
            # caller with a non-zero exit code so the workflow routes via
            # reject-bias.
            exit_code = 1
            stderr = f"OpenRouter HTTPError {exc.code}: {exc.reason}"
            logger.warning(
                json.dumps(
                    {
                        "event": "models.openrouter.http_error",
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
            #   - JSONDecodeError / UnicodeDecodeError -- garbage bytes
            #   - RuntimeError -- non-object JSON body (raised in _post_with_retry)
            #   - ValueError -- urllib's "Invalid header value" if a key
            #     somehow contains CR/LF after the strip-guard (defense in depth)
            exit_code = 1
            stderr = f"openrouter invoke failed: {type(exc).__name__}: {exc}"
            logger.warning(
                json.dumps(
                    {
                        "event": "models.openrouter.invoke_failed",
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
                    "models.openrouter.transcript_write_failed",
                    extra={"role": role, "run_id": run_dir.run_id, "error": str(exc)},
                )
            try:
                run_dir.update_exit_codes({role: exit_code})
            except OSError as exc:
                logger.warning(
                    "models.openrouter.exit_codes_write_failed",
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
