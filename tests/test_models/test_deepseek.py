"""Tests for :class:`void_furnace.models.deepseek.DeepSeekAdapter`.

Test strategy: stub ``urllib.request.urlopen`` at the module level so the
adapter's HTTPS call surface is exercised end-to-end (request build +
auth header + body shape + response parsing + retry policy) without ever
touching the network.

KDD-11 OAuth-wins is asserted by:
  1. Setting ``ANTHROPIC_API_KEY`` to a sentinel and confirming the
     adapter's request headers never include it.
  2. Asserting :class:`DeepSeekAdapter` reads only ``DEEPSEEK_API_KEY``.

Retry policy is asserted with a stateful stub that returns a sequenced
list of side-effects (raise then return) so we can confirm exactly N
attempts were made.
"""

from __future__ import annotations

import io
import json
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

import pytest

from void_furnace.models import (
    DeepSeekAdapter,
    DeepSeekAuthError,
    ModelClient,
    RoleAssignment,
    deepseek,
)
from void_furnace.types import RoleResult

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _canned_response(
    *,
    content: str = "Hello, world.",
    prompt_tokens: int = 12,
    completion_tokens: int = 3,
) -> dict[str, Any]:
    """Canonical DeepSeek chat-completions response body."""
    return {
        "id": "chatcmpl-test",
        "object": "chat.completion",
        "model": "deepseek-chat",
        "choices": [
            {
                "index": 0,
                "message": {"role": "assistant", "content": content},
                "finish_reason": "stop",
            }
        ],
        "usage": {
            "prompt_tokens": prompt_tokens,
            "completion_tokens": completion_tokens,
            "total_tokens": prompt_tokens + completion_tokens,
        },
    }


class _FakeResp:
    """Minimal urlopen()-context-manager double.

    DeepSeekAdapter's urlopen consumer:
      ``with urlopen(req, timeout=...) as resp: body = resp.read()``
    so we need ``__enter__``, ``__exit__``, and a ``read()`` method.
    """

    def __init__(self, body: bytes) -> None:
        self._buf = io.BytesIO(body)

    def __enter__(self) -> _FakeResp:
        return self

    def __exit__(self, *exc: object) -> None:
        return None

    def read(self) -> bytes:
        return self._buf.read()


def _install_urlopen(
    monkeypatch: pytest.MonkeyPatch,
    side_effects: list[object],
    captured: list[urllib.request.Request] | None = None,
) -> None:
    """Install a stub for ``urllib.request.urlopen`` that walks
    ``side_effects`` one entry per call.

    Each entry is either:
      - a ``dict`` (interpreted as a response body; wrapped in _FakeResp)
      - an ``Exception`` instance (raised)
      - a ``_FakeResp`` (returned as-is)
      - raw ``bytes`` (wrapped in _FakeResp -- lets tests inject
        non-JSON / non-UTF-8 bodies that would crash json.loads)

    When ``captured`` is provided, each call appends its ``Request``
    argument so the test can inspect headers / body.

    Patches ``deepseek.urllib.request.urlopen`` -- the adapter imports
    the submodule and references ``urllib.request.urlopen`` through it,
    so monkeypatching the submodule attribute is the right hook.

    Test-isolation note: the retry loop sleeps on backoff between
    attempts, so we also patch :func:`time.sleep` to a no-op via the
    ``_suppress_retry_sleep`` autouse fixture below. Tests that
    exercise retry paths therefore run in millisecond order.
    """
    calls = iter(side_effects)
    cap = captured if captured is not None else []

    def fake_urlopen(req: urllib.request.Request, timeout: float | int | None = None) -> _FakeResp:
        cap.append(req)
        try:
            effect = next(calls)
        except StopIteration as e:  # pragma: no cover -- programming error in a test
            raise AssertionError("urlopen called more times than side_effects provided") from e
        if isinstance(effect, Exception):
            raise effect
        if isinstance(effect, _FakeResp):
            return effect
        if isinstance(effect, dict):
            return _FakeResp(json.dumps(effect).encode("utf-8"))
        if isinstance(effect, bytes):
            return _FakeResp(effect)
        raise AssertionError(  # pragma: no cover
            f"unsupported side-effect type: {type(effect).__name__}"
        )

    monkeypatch.setattr(deepseek.urllib.request, "urlopen", fake_urlopen)


def _make_http_error(code: int, reason: str = "Test") -> urllib.error.HTTPError:
    """Construct an HTTPError with the given status code."""
    return urllib.error.HTTPError(
        url="https://api.deepseek.com/v1/chat/completions",
        code=code,
        msg=reason,
        hdrs=None,  # type: ignore[arg-type]
        fp=None,
    )


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def _suppress_retry_sleep(monkeypatch: pytest.MonkeyPatch) -> None:
    """Replace ``time.sleep`` (the retry loop's backoff substrate) with
    a no-op so retry-exercising tests run in milliseconds instead of
    seconds.

    Patching at the module-level ``time.sleep`` is the cheapest hook
    that catches both the deepseek adapter's direct ``time.sleep`` and
    any indirect callers.
    """
    monkeypatch.setattr(time, "sleep", lambda _s: None)


@pytest.fixture
def assignment() -> RoleAssignment:
    """Default :class:`RoleAssignment` for adapter tests."""
    return RoleAssignment(provider="deepseek", model_id="deepseek-chat")


# ---------------------------------------------------------------------------
# Happy path + wire shape (merged: was 3 separate tests, now 1)
# ---------------------------------------------------------------------------


def test_invoke_happy_path_parses_response(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, assignment: RoleAssignment
) -> None:
    """Single 200 response -> RoleResult with content as stdout,
    token_usage mapped from DeepSeek's ``usage`` block with
    ``source="deepseek"``. Also exercises the full wire shape (URL,
    body fields) since those are part of the same happy-path
    assertion -- splitting them into separate tests just duplicates
    the urlopen-stub setup."""
    captured: list[urllib.request.Request] = []
    _install_urlopen(
        monkeypatch,
        [_canned_response(content="OK!", prompt_tokens=42, completion_tokens=7)],
        captured,
    )
    adapter = DeepSeekAdapter(api_key="test-key")
    result = adapter.invoke(
        "coder",
        "do the thing",
        assignment=assignment,
        cwd=tmp_path,
        timeout_s=30,
    )

    # Result shape
    assert isinstance(result, RoleResult)
    assert result.stdout == "OK!"
    assert result.stderr == ""
    assert result.exit_code == 0
    assert result.killed is False
    assert result.token_usage is not None
    assert result.token_usage["source"] == "deepseek"
    assert result.token_usage["input_tokens"] == 42
    assert result.token_usage["output_tokens"] == 7
    assert result.token_usage["cache_read_tokens"] == 0

    # Exactly one urlopen call -- no retries needed on 200.
    assert len(captured) == 1
    req = captured[0]

    # URL
    assert req.full_url == "https://api.deepseek.com/v1/chat/completions"

    # Body shape (formerly test_invoke_wire_body_shape)
    body = req.data
    assert isinstance(body, bytes)
    parsed = json.loads(body)
    assert parsed["model"] == "deepseek-chat"
    assert parsed["messages"] == [{"role": "user", "content": "do the thing"}]
    assert parsed["temperature"] == 0.0
    assert parsed["max_tokens"] == 8192


def test_invoke_sends_bearer_auth_header(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, assignment: RoleAssignment
) -> None:
    """Authorization header MUST be ``Bearer <api_key>``."""
    captured: list[urllib.request.Request] = []
    _install_urlopen(monkeypatch, [_canned_response()], captured)
    adapter = DeepSeekAdapter(api_key="secret-token-xyz")
    adapter.invoke("triage", "p", assignment=assignment, cwd=tmp_path, timeout_s=30)
    assert len(captured) == 1
    req = captured[0]
    # urllib normalizes header names to title-case ("Authorization").
    assert req.get_header("Authorization") == "Bearer secret-token-xyz"
    assert req.get_header("Content-type") == "application/json"


def test_invoke_strips_whitespace_from_api_key(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, assignment: RoleAssignment
) -> None:
    """API key with trailing CR/LF (paste accident from secrets.env
    editing) MUST be stripped before being interpolated into the
    Bearer header. Without the strip-guard, ``urllib.request`` raises
    ``ValueError("Invalid header value")`` from deep inside urlopen
    and the factory tick dies with an uncaught exception.

    Asserts both the env-var path and the ctor path strip whitespace
    and that the final Bearer header has no CR/LF in the value.
    """
    captured: list[urllib.request.Request] = []
    _install_urlopen(
        monkeypatch,
        [_canned_response(), _canned_response()],
        captured,
    )

    # Env-var path: trailing \r\n stripped
    monkeypatch.setenv("DEEPSEEK_API_KEY", "env-key\r\n")
    DeepSeekAdapter().invoke("triage", "p", assignment=assignment, cwd=tmp_path, timeout_s=10)
    header = captured[0].get_header("Authorization")
    assert header == "Bearer env-key"
    assert "\r" not in header
    assert "\n" not in header

    # Ctor path: trailing whitespace stripped
    DeepSeekAdapter(api_key="  ctor-key\n").invoke(
        "triage", "p", assignment=assignment, cwd=tmp_path, timeout_s=10
    )
    header2 = captured[1].get_header("Authorization")
    assert header2 == "Bearer ctor-key"
    assert "\r" not in header2
    assert "\n" not in header2


# ---------------------------------------------------------------------------
# Retry policy (429 / 5xx / network errors)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "code,reason",
    [
        (408, "Request Timeout"),
        (425, "Too Early"),
        (429, "Too Many Requests"),
        (500, "Internal Server Error"),
        (502, "Bad Gateway"),
        (503, "Service Unavailable"),
    ],
)
def test_invoke_retries_on_retryable_http_codes(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    assignment: RoleAssignment,
    code: int,
    reason: str,
) -> None:
    """All retryable HTTP codes follow the same shape: first call
    raises the error; second call returns a canned 200; the adapter
    returns the successful body."""
    captured: list[urllib.request.Request] = []
    _install_urlopen(
        monkeypatch,
        [_make_http_error(code, reason), _canned_response(content="ok-after-retry")],
        captured,
    )
    result = DeepSeekAdapter(api_key="k").invoke(
        "triage", "p", assignment=assignment, cwd=tmp_path, timeout_s=10
    )
    assert result.exit_code == 0
    assert result.stdout == "ok-after-retry"
    assert len(captured) == 2


@pytest.mark.parametrize("code", [400, 401, 403, 404])
def test_invoke_does_not_retry_on_non_retryable_4xx(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    assignment: RoleAssignment,
    code: int,
) -> None:
    """4xx codes outside the rate-shape allowlist MUST propagate
    immediately -- no retry budget spent, no spurious server load.
    The adapter surfaces a non-zero RoleResult (workflow then routes
    via reject-bias). Exactly one urlopen call."""
    captured: list[urllib.request.Request] = []
    _install_urlopen(
        monkeypatch,
        [_make_http_error(code, "Client Error")],
        captured,
    )
    result = DeepSeekAdapter(api_key="k").invoke(
        "triage", "p", assignment=assignment, cwd=tmp_path, timeout_s=10
    )
    assert result.exit_code != 0
    assert str(code) in result.stderr
    assert len(captured) == 1


def test_invoke_retries_on_url_error_then_exhausts(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, assignment: RoleAssignment
) -> None:
    """All 3 attempts raise URLError; the adapter surfaces a non-zero
    RoleResult after the budget is exhausted."""
    captured: list[urllib.request.Request] = []
    _install_urlopen(
        monkeypatch,
        [
            urllib.error.URLError("connection refused"),
            urllib.error.URLError("connection refused"),
            urllib.error.URLError("connection refused"),
        ],
        captured,
    )
    result = DeepSeekAdapter(api_key="k").invoke(
        "triage", "p", assignment=assignment, cwd=tmp_path, timeout_s=10
    )
    assert result.exit_code != 0
    assert "connection refused" in result.stderr
    assert len(captured) == 3


def test_invoke_retries_on_timeout_error_then_succeeds(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, assignment: RoleAssignment
) -> None:
    """TimeoutError on first attempt is retryable; second attempt succeeds."""
    captured: list[urllib.request.Request] = []
    _install_urlopen(
        monkeypatch,
        [TimeoutError("socket timeout"), _canned_response(content="late-but-fine")],
        captured,
    )
    result = DeepSeekAdapter(api_key="k").invoke(
        "triage", "p", assignment=assignment, cwd=tmp_path, timeout_s=10
    )
    assert result.exit_code == 0
    assert result.stdout == "late-but-fine"
    assert len(captured) == 2


def test_invoke_retry_respects_total_timeout_budget(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, assignment: RoleAssignment
) -> None:
    """Cumulative wall-clock for all retry attempts (urlopen + backoff)
    MUST be capped by the caller's ``timeout_s``. Drive a fake clock so
    the 2nd attempt's deadline-remaining check trips the early-exit
    branch in :func:`_post_with_retry`.

    Scenario: timeout_s=5. First attempt raises URLError at t=0.
    Backoff would sleep ~1s. Before the 2nd attempt we advance the
    fake clock past the deadline so the loop exits with the URLError
    rather than spinning through all 3 attempts.
    """
    # Drive monotonic clock manually
    clock = {"t": 0.0}

    def fake_monotonic() -> float:
        return clock["t"]

    monkeypatch.setattr(deepseek.time, "monotonic", fake_monotonic)

    # Sleep is already a no-op (autouse fixture), but make it also
    # advance the clock past the deadline to trip the early-exit.
    def fake_sleep(_s: float) -> None:
        clock["t"] = 100.0  # blow past any deadline

    monkeypatch.setattr(deepseek.time, "sleep", fake_sleep)

    captured: list[urllib.request.Request] = []
    _install_urlopen(
        monkeypatch,
        [
            urllib.error.URLError("first attempt fails"),
            # If the loop incorrectly proceeds, we'd consume this -- but
            # the deadline guard should exit BEFORE attempt 2 runs.
            _canned_response(content="should-not-reach"),
            _canned_response(content="should-not-reach"),
        ],
        captured,
    )
    result = DeepSeekAdapter(api_key="k").invoke(
        "triage", "p", assignment=assignment, cwd=tmp_path, timeout_s=5
    )
    # Adapter caught the URLError after the budget was blown.
    assert result.exit_code != 0
    assert "first attempt fails" in result.stderr
    # Critically: only one urlopen call. Attempt 2 never fired because
    # the deadline guard caught it.
    assert len(captured) == 1


# ---------------------------------------------------------------------------
# Auth resolution
# ---------------------------------------------------------------------------


def test_invoke_reads_deepseek_api_key_env(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, assignment: RoleAssignment
) -> None:
    """No ctor key, env var set -> env wins."""
    monkeypatch.setenv("DEEPSEEK_API_KEY", "from-env")
    captured: list[urllib.request.Request] = []
    _install_urlopen(monkeypatch, [_canned_response()], captured)
    DeepSeekAdapter().invoke("triage", "p", assignment=assignment, cwd=tmp_path, timeout_s=10)
    assert captured[0].get_header("Authorization") == "Bearer from-env"


def test_invoke_ctor_key_beats_env(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, assignment: RoleAssignment
) -> None:
    """Ctor api_key wins over env var (precedence: arg > env)."""
    monkeypatch.setenv("DEEPSEEK_API_KEY", "from-env")
    captured: list[urllib.request.Request] = []
    _install_urlopen(monkeypatch, [_canned_response()], captured)
    DeepSeekAdapter(api_key="from-ctor").invoke(
        "triage", "p", assignment=assignment, cwd=tmp_path, timeout_s=10
    )
    assert captured[0].get_header("Authorization") == "Bearer from-ctor"


@pytest.mark.parametrize("env_value", [None, "", "   ", "\n", "\r\n\t "])
def test_invoke_raises_auth_error_when_key_missing_or_whitespace(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    assignment: RoleAssignment,
    env_value: str | None,
) -> None:
    """No ctor key + env var missing/empty/whitespace-only -> raise
    :class:`DeepSeekAuthError` BEFORE the HTTP call (no urlopen
    attempt at all). The whitespace-only cases defend against a
    misformatted secrets.env line like ``DEEPSEEK_API_KEY=`` or a
    stray paste."""
    if env_value is None:
        monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
    else:
        monkeypatch.setenv("DEEPSEEK_API_KEY", env_value)

    def fail_urlopen(*_a: object, **_kw: object) -> _FakeResp:  # pragma: no cover
        raise AssertionError("urlopen MUST NOT be called when api key is missing")

    monkeypatch.setattr(deepseek.urllib.request, "urlopen", fail_urlopen)
    with pytest.raises(DeepSeekAuthError, match="DEEPSEEK_API_KEY"):
        DeepSeekAdapter().invoke("triage", "p", assignment=assignment, cwd=tmp_path, timeout_s=10)


def test_does_not_read_anthropic_or_claude_oauth_env(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, assignment: RoleAssignment
) -> None:
    """KDD-11 regression guard. Setting Anthropic-side env vars MUST NOT
    influence the DeepSeek adapter's auth resolution.

    Auth resolution falls back ONLY to DEEPSEEK_API_KEY. With it
    unset, DeepSeekAuthError fires even when CLAUDE_CODE_OAUTH_TOKEN
    and ANTHROPIC_API_KEY are set.
    """
    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "sk-ant-oat01-should-be-ignored")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-api-should-be-ignored")
    with pytest.raises(DeepSeekAuthError):
        DeepSeekAdapter().invoke("triage", "p", assignment=assignment, cwd=tmp_path, timeout_s=10)


# ---------------------------------------------------------------------------
# Malformed response handling (M3 -- broaden the except clause in invoke())
# ---------------------------------------------------------------------------


def test_invoke_returns_error_result_on_malformed_json(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, assignment: RoleAssignment
) -> None:
    """Garbage bytes that aren't valid JSON -> JSONDecodeError caught
    and surfaced as a non-zero RoleResult, NOT propagated to the
    workflow caller."""
    _install_urlopen(monkeypatch, [b"not valid json {{{"])
    result = DeepSeekAdapter(api_key="k").invoke(
        "triage", "p", assignment=assignment, cwd=tmp_path, timeout_s=10
    )
    assert result.exit_code == 1
    assert "JSONDecodeError" in result.stderr
    assert isinstance(result, RoleResult)


def test_invoke_returns_error_result_on_non_object_json(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, assignment: RoleAssignment
) -> None:
    """Valid JSON but not an object (e.g. an array) -> RuntimeError
    raised inside ``_post_with_retry`` then caught in ``invoke``."""
    _install_urlopen(monkeypatch, [b"[]"])
    result = DeepSeekAdapter(api_key="k").invoke(
        "triage", "p", assignment=assignment, cwd=tmp_path, timeout_s=10
    )
    assert result.exit_code == 1
    assert "not a JSON object" in result.stderr


def test_invoke_returns_error_result_on_non_utf8_bytes(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, assignment: RoleAssignment
) -> None:
    """Non-UTF-8 bytes that can't even be decoded -> caught and
    surfaced. The exact exception type can be either UnicodeDecodeError
    or JSONDecodeError depending on whether json.loads tries to
    pre-decode; both are in the broadened except clause."""
    _install_urlopen(monkeypatch, [b"\xff\xfe garbage"])
    result = DeepSeekAdapter(api_key="k").invoke(
        "triage", "p", assignment=assignment, cwd=tmp_path, timeout_s=10
    )
    assert result.exit_code == 1
    # Either Unicode-side or JSON-side failure -- both are acceptable
    # decode-error shapes and both are in the except clause.
    assert "UnicodeDecodeError" in result.stderr or "JSONDecodeError" in result.stderr


# ---------------------------------------------------------------------------
# Edge-case response shapes (M4-M7 additions)
# ---------------------------------------------------------------------------


def test_invoke_handles_empty_choices(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, assignment: RoleAssignment
) -> None:
    """A response with ``choices: []`` (e.g. server-side content
    filter stripped the only choice) MUST surface as a non-zero
    RoleResult with a clear stderr signal -- otherwise the operator
    debugging a workflow rejection sees an opaque empty stdout."""
    body = {"choices": [], "usage": {"prompt_tokens": 5, "completion_tokens": 0}}
    _install_urlopen(monkeypatch, [body])
    result = DeepSeekAdapter(api_key="k").invoke(
        "triage", "p", assignment=assignment, cwd=tmp_path, timeout_s=10
    )
    assert result.exit_code == 1
    assert result.stdout == ""
    assert "empty choices" in result.stderr
    assert "content filter" in result.stderr


def test_invoke_handles_missing_usage_block(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, assignment: RoleAssignment
) -> None:
    """A response without a ``usage`` field MUST NOT crash. The
    adapter zeros out the token counts (input=0, output=0) while
    keeping ``source="deepseek"`` so the cost ledger entry is
    well-formed."""
    body = {
        "choices": [
            {
                "index": 0,
                "message": {"role": "assistant", "content": "no-usage-here"},
                "finish_reason": "stop",
            }
        ],
        # No "usage" key
    }
    _install_urlopen(monkeypatch, [body])
    result = DeepSeekAdapter(api_key="k").invoke(
        "triage", "p", assignment=assignment, cwd=tmp_path, timeout_s=10
    )
    assert result.exit_code == 0
    assert result.stdout == "no-usage-here"
    assert result.token_usage is not None
    assert result.token_usage["input_tokens"] == 0
    assert result.token_usage["output_tokens"] == 0
    assert result.token_usage["source"] == "deepseek"


# ---------------------------------------------------------------------------
# Param overrides
# ---------------------------------------------------------------------------


def test_invoke_honors_temperature_and_max_tokens_overrides(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """assignment.params overrides the (0.0, 8192) defaults."""
    assignment = RoleAssignment(
        provider="deepseek",
        model_id="deepseek-chat",
        params={"temperature": 0.5, "max_tokens": 1024},
    )
    captured: list[urllib.request.Request] = []
    _install_urlopen(monkeypatch, [_canned_response()], captured)
    DeepSeekAdapter(api_key="k").invoke(
        "triage", "p", assignment=assignment, cwd=tmp_path, timeout_s=10
    )
    body = json.loads(captured[0].data)  # type: ignore[arg-type]
    assert body["temperature"] == 0.5
    assert body["max_tokens"] == 1024


# ---------------------------------------------------------------------------
# Protocol-required kwargs the adapter accepts and ignores
# ---------------------------------------------------------------------------


def test_invoke_accepts_and_ignores_claude_bin_kwarg(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, assignment: RoleAssignment
) -> None:
    """``claude_bin`` is on the :class:`ModelClient` Protocol because
    :class:`AnthropicCliAdapter` needs it. Non-Anthropic adapters MUST
    accept-and-ignore it -- otherwise workflows that pass it would
    TypeError on the DeepSeek call site (iter-2 H2 fix)."""
    _install_urlopen(monkeypatch, [_canned_response()])
    result = DeepSeekAdapter(api_key="k").invoke(
        "triage",
        "p",
        assignment=assignment,
        cwd=tmp_path,
        timeout_s=10,
        claude_bin="/fake/claude",  # MUST NOT crash
    )
    assert result.exit_code == 0


def test_invoke_accepts_run_dir_and_writes_transcript_and_exit_codes(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, assignment: RoleAssignment
) -> None:
    """When ``run_dir`` is passed, BOTH ``transcripts/<role>.log`` AND
    ``exit_codes.json`` MUST be written -- mirrors
    :func:`subprocess_runner.run_role`. Previously this test only
    verified the transcript write; the exit-codes side was silently
    not asserted."""
    from void_furnace import run_dir as run_dir_mod

    _install_urlopen(monkeypatch, [_canned_response(content="logged-text")])
    run_dir = run_dir_mod.init(
        runs_dir=tmp_path,
        run_id="01TESTRUNIDDEEPSEEK0000000",
        issue_number=999,
        role="triage",
    )
    DeepSeekAdapter(api_key="k").invoke(
        "triage",
        "p",
        assignment=assignment,
        cwd=tmp_path,
        timeout_s=10,
        run_dir=run_dir,
    )
    # Transcript
    transcript_path = run_dir.path / "transcripts" / "triage.log"
    assert transcript_path.exists()
    transcript = transcript_path.read_text(encoding="utf-8")
    assert "logged-text" in transcript
    # Exit codes (the missed assertion)
    assert run_dir.exit_codes_path.exists()
    exit_codes = json.loads(run_dir.exit_codes_path.read_text(encoding="utf-8"))
    assert exit_codes.get("triage") == 0


# ---------------------------------------------------------------------------
# Protocol satisfaction
# ---------------------------------------------------------------------------


def test_deepseek_adapter_satisfies_model_client_protocol() -> None:
    """@runtime_checkable Protocol structural check -- adapter MUST be
    isinstance-compatible with :class:`ModelClient`. Also covers the
    ``provider == "deepseek"`` invariant since the Protocol declares
    it as a settable attribute."""
    adapter = DeepSeekAdapter(api_key="k")
    assert isinstance(adapter, ModelClient)
    assert adapter.provider == "deepseek"
