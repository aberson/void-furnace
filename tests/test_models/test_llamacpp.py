"""Tests for :class:`void_furnace.models.llamacpp.LlamaCppAdapter`.

Test strategy: stub ``urllib.request.urlopen`` at the module level so the
adapter's HTTP call surface is exercised end-to-end (request build +
body shape + response parsing + retry policy) without ever touching the
network or a real ``llama-server``.

Credential-free is asserted by:
  1. The request carrying NO ``Authorization`` header (only
     ``Content-Type``).
  2. Setting every API-key env var (Anthropic/DeepSeek/OpenRouter) to a
     sentinel and confirming the adapter still succeeds and never reads
     them (no auth-error path exists at all).

The local-endpoint resolution (host/port/endpoint from
``assignment.params``) is asserted against the captured Request's URL.

Retry policy is asserted with a stateful stub that returns a sequenced
list of side-effects (raise then return) so we can confirm exactly N
attempts were made. ``time.sleep`` is no-op'd via an autouse fixture so
retry-exercising tests run in milliseconds.
"""

from __future__ import annotations

import io
import json
import time
import urllib.error
import urllib.request
from pathlib import Path
from textwrap import dedent
from typing import Any

import pytest

from void_furnace.models import (
    LlamaCppAdapter,
    ModelClient,
    RoleAssignment,
    llamacpp,
)
from void_furnace.models.config import _parse_models_toml_str
from void_furnace.types import RoleResult

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _canned_response(
    *,
    content: str = "Hello, world.",
    prompt_tokens: int = 12,
    completion_tokens: int = 3,
    model: str = "qwen3-coder-30b",
) -> dict[str, Any]:
    """Canonical llama-server (OpenAI-compatible) chat-completions body."""
    return {
        "id": "chatcmpl-test-01",
        "object": "chat.completion",
        "model": model,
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
    """Minimal urlopen()-context-manager double."""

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
    argument so the test can inspect headers / body / URL.

    Patches ``llamacpp.urllib.request.urlopen`` -- the adapter imports
    the submodule and references ``urllib.request.urlopen`` through it.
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

    monkeypatch.setattr(llamacpp.urllib.request, "urlopen", fake_urlopen)


def _make_http_error(code: int, reason: str = "Test") -> urllib.error.HTTPError:
    """Construct an HTTPError with the given status code."""
    return urllib.error.HTTPError(
        url="http://127.0.0.1:8080/v1/chat/completions",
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
    """No-op ``time.sleep`` so retry-exercising tests run in milliseconds."""
    monkeypatch.setattr(time, "sleep", lambda _s: None)


@pytest.fixture
def assignment() -> RoleAssignment:
    """Default :class:`RoleAssignment` for adapter tests (default endpoint)."""
    return RoleAssignment(provider="llamacpp", model_id="qwen3-coder-30b")


# ---------------------------------------------------------------------------
# Happy path + wire shape
# ---------------------------------------------------------------------------


def test_invoke_happy_path_parses_response(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, assignment: RoleAssignment
) -> None:
    """Single 200 response -> RoleResult with content as stdout,
    token_usage mapped from the OpenAI ``usage`` block with
    ``source="llamacpp"``. Also exercises the wire shape (URL, body)."""
    captured: list[urllib.request.Request] = []
    _install_urlopen(
        monkeypatch,
        [_canned_response(content="OK!", prompt_tokens=42, completion_tokens=7)],
        captured,
    )
    result = LlamaCppAdapter().invoke(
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
    assert result.token_usage["source"] == "llamacpp"
    assert result.token_usage["input_tokens"] == 42
    assert result.token_usage["output_tokens"] == 7
    assert result.token_usage["cache_read_tokens"] == 0

    # Exactly one urlopen call -- no retries needed on 200.
    assert len(captured) == 1
    req = captured[0]

    # URL: default local host:port + chat-completions path
    assert req.full_url == "http://127.0.0.1:8080/v1/chat/completions"

    # Body shape -- model_id passed through verbatim
    body = req.data
    assert isinstance(body, bytes)
    parsed = json.loads(body)
    assert parsed["model"] == "qwen3-coder-30b"
    assert parsed["messages"] == [{"role": "user", "content": "do the thing"}]
    assert parsed["temperature"] == 0.0
    assert parsed["max_tokens"] == 8192


def test_invoke_sends_no_authorization_header(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, assignment: RoleAssignment
) -> None:
    """Credential-free: the local llama-server has no API key, so the
    request MUST NOT carry an ``Authorization`` header. The ONLY header
    is ``Content-Type: application/json``."""
    captured: list[urllib.request.Request] = []
    _install_urlopen(monkeypatch, [_canned_response()], captured)
    LlamaCppAdapter().invoke("triage", "p", assignment=assignment, cwd=tmp_path, timeout_s=10)
    req = captured[0]
    # urllib normalizes header names to title-case.
    assert req.get_header("Authorization") is None
    assert req.get_header("Content-type") == "application/json"


def test_invoke_does_not_read_any_api_key_env(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, assignment: RoleAssignment
) -> None:
    """Credential-free regression guard (Phase OSS premise: zero paid API).

    With EVERY common provider API-key env var set to a poison value, the
    llamacpp adapter MUST ignore them entirely: no ``Authorization`` header
    and the poison value must not leak into ANY part of the request (URL,
    headers, or body). The weaker ``test_invoke_sends_no_authorization_header``
    above does not set these env vars, so it would NOT catch a regression
    where the adapter starts reading ``ANTHROPIC_API_KEY``. This is the guard
    a Step-6 "test hygiene" cleanup deleted (commit 51fe296); restored here.
    """
    poison = "POISON-DO-NOT-SEND-abc123"
    for var in (
        "ANTHROPIC_API_KEY",
        "ANTHROPIC_AUTH_TOKEN",
        "CLAUDE_CODE_OAUTH_TOKEN",
        "OPENAI_API_KEY",
    ):
        monkeypatch.setenv(var, poison)
    captured: list[urllib.request.Request] = []
    _install_urlopen(monkeypatch, [_canned_response()], captured)
    LlamaCppAdapter().invoke("triage", "p", assignment=assignment, cwd=tmp_path, timeout_s=10)
    req = captured[0]
    assert req.get_header("Authorization") is None
    assert poison not in req.full_url
    body = req.data if isinstance(req.data, bytes) else b""
    assert poison.encode() not in body
    for _name, value in req.header_items():
        assert poison not in str(value)


# ---------------------------------------------------------------------------
# Endpoint resolution (host / port / endpoint params)
# ---------------------------------------------------------------------------


def test_invoke_uses_host_and_port_params(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """``params['host']`` + ``params['port']`` override the default
    ``127.0.0.1:8080`` and assemble the local URL."""
    assignment = RoleAssignment(
        provider="llamacpp",
        model_id="qwen3-coder-30b",
        params={"host": "192.168.1.5", "port": 9090},
    )
    captured: list[urllib.request.Request] = []
    _install_urlopen(monkeypatch, [_canned_response()], captured)
    LlamaCppAdapter().invoke("triage", "p", assignment=assignment, cwd=tmp_path, timeout_s=10)
    assert captured[0].full_url == "http://192.168.1.5:9090/v1/chat/completions"


def test_invoke_uses_endpoint_param_base_url(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A single ``endpoint`` (base URL) param overrides host+port; the
    chat-completions path is appended (e.g. for a ``llama-swap`` front)."""
    assignment = RoleAssignment(
        provider="llamacpp",
        model_id="qwen3-coder-30b",
        params={"endpoint": "http://swap-host:8000"},
    )
    captured: list[urllib.request.Request] = []
    _install_urlopen(monkeypatch, [_canned_response()], captured)
    LlamaCppAdapter().invoke("triage", "p", assignment=assignment, cwd=tmp_path, timeout_s=10)
    assert captured[0].full_url == "http://swap-host:8000/v1/chat/completions"


def test_invoke_endpoint_param_already_includes_path_not_doubled(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """If the operator already supplied the full
    ``/v1/chat/completions`` path, it is NOT double-appended."""
    assignment = RoleAssignment(
        provider="llamacpp",
        model_id="qwen3-coder-30b",
        params={"base_url": "http://h:1234/v1/chat/completions"},
    )
    captured: list[urllib.request.Request] = []
    _install_urlopen(monkeypatch, [_canned_response()], captured)
    LlamaCppAdapter().invoke("triage", "p", assignment=assignment, cwd=tmp_path, timeout_s=10)
    assert captured[0].full_url == "http://h:1234/v1/chat/completions"


# ---------------------------------------------------------------------------
# models.toml -> adapter endpoint resolution (Phase CV Step 12, A1 migration)
#
# Proves that an operator who UNCOMMENTS a Windows `endpoint=` param in a
# harness models.toml gets that server: the param is parsed by the production
# config loader (_parse_models_toml_str) and resolved by the production adapter
# seam (llamacpp._resolve_endpoint). The adapter already supports this
# (models/llamacpp.py:144-173); these lock the models.toml -> adapter path so
# the A1 flip is a config change with no adapter change.
# ---------------------------------------------------------------------------

#: Repo root from this test file (tests/test_models/ -> parents[2]).
_REPO_ROOT = Path(__file__).resolve().parents[2]


def test_models_toml_windows_endpoint_param_resolves_through_adapter() -> None:
    """A Windows `endpoint=` param parsed from models.toml resolves through the
    adapter to the right ``/v1/chat/completions`` URL (the A1 done-when)."""
    toml_text = dedent(
        """
        [roles.coder]
        provider = "llamacpp_agentic"
        model_id = "coder-30b"
        [roles.coder.params]
        endpoint = "http://172.20.16.1:8080"
        """
    )
    coder = _parse_models_toml_str(toml_text, validate_env=False)["coder"]
    # The param survived the config round-trip...
    assert coder.params["endpoint"] == "http://172.20.16.1:8080"
    # ...and the production adapter seam appends the chat-completions path.
    assert llamacpp._resolve_endpoint(coder.params) == "http://172.20.16.1:8080/v1/chat/completions"


def test_models_toml_windows_endpoint_with_full_path_not_doubled() -> None:
    """If the models.toml endpoint already carries the full path, the adapter
    does NOT double-append it."""
    toml_text = dedent(
        """
        [roles.validator]
        provider = "llamacpp"
        model_id = "coder-30b"
        [roles.validator.params]
        endpoint = "http://172.20.16.1:8080/v1/chat/completions"
        """
    )
    validator = _parse_models_toml_str(toml_text, validate_env=False)["validator"]
    assert (
        llamacpp._resolve_endpoint(validator.params)
        == "http://172.20.16.1:8080/v1/chat/completions"
    )


def test_models_toml_host_port_params_resolve_without_endpoint() -> None:
    """The host/port fallback path also works from models.toml params (an
    operator may point at the Windows host via host+port instead of endpoint)."""
    toml_text = dedent(
        """
        [roles.triage]
        provider = "llamacpp"
        model_id = "coder-30b"
        [roles.triage.params]
        host = "172.20.16.1"
        port = 8080
        """
    )
    triage = _parse_models_toml_str(toml_text, validate_env=False)["triage"]
    assert (
        llamacpp._resolve_endpoint(triage.params) == "http://172.20.16.1:8080/v1/chat/completions"
    )


def test_shipped_v5_models_toml_resolves_default_wsl_endpoint() -> None:
    """LIVE-path guard: the SHIPPED harness/v5/models.toml carries NO active
    ``endpoint``/``base_url`` param on any role (the A1 block is commented until
    Step 12), so every role resolves the default ``127.0.0.1:8080`` -- the WSL
    inference path is unchanged."""
    v5 = _REPO_ROOT / "harness" / "v5" / "models.toml"
    assert v5.is_file(), f"expected shipped config at {v5}"
    roles = _parse_models_toml_str(v5.read_text(encoding="utf-8"), validate_env=False)
    assert roles, "v5 models.toml parsed no roles"
    for role, assignment in roles.items():
        assert "endpoint" not in assignment.params, f"{role} has an ACTIVE endpoint param"
        assert "base_url" not in assignment.params, f"{role} has an ACTIVE base_url param"
        assert (
            llamacpp._resolve_endpoint(assignment.params)
            == "http://127.0.0.1:8080/v1/chat/completions"
        )


def test_invoke_uses_models_toml_windows_endpoint_end_to_end(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Integration through the production caller: an assignment built from a
    parsed models.toml Windows endpoint, run through ``LlamaCppAdapter.invoke``,
    actually POSTs to the Windows chat-completions URL."""
    toml_text = dedent(
        """
        [roles.coder]
        provider = "llamacpp"
        model_id = "coder-30b"
        [roles.coder.params]
        endpoint = "http://172.20.16.1:8080"
        """
    )
    coder = _parse_models_toml_str(toml_text, validate_env=False)["coder"]
    captured: list[urllib.request.Request] = []
    _install_urlopen(monkeypatch, [_canned_response()], captured)
    LlamaCppAdapter().invoke("coder", "p", assignment=coder, cwd=tmp_path, timeout_s=10)
    assert captured[0].full_url == "http://172.20.16.1:8080/v1/chat/completions"


# ---------------------------------------------------------------------------
# _extract_response_text + _usage_from_payload (unit)
# ---------------------------------------------------------------------------


def test_extract_response_text_happy() -> None:
    assert llamacpp._extract_response_text(_canned_response(content="hi")) == "hi"


@pytest.mark.parametrize(
    "payload",
    [
        {},  # no choices
        {"choices": []},  # empty list
        {"choices": "nope"},  # wrong type
        {"choices": ["notadict"]},  # first not a dict
        {"choices": [{"message": "notadict"}]},  # message not a dict
        {"choices": [{"message": {"content": 123}}]},  # content not a str
        {"choices": [{"message": {}}]},  # no content key
    ],
)
def test_extract_response_text_malformed_returns_empty(payload: dict[str, Any]) -> None:
    """Every malformed-path returns empty string (caller surfaces a soft
    failure), never crashes."""
    assert llamacpp._extract_response_text(payload) == ""


def test_usage_from_payload_maps_tokens_and_source() -> None:
    usage = llamacpp._usage_from_payload(_canned_response(prompt_tokens=99, completion_tokens=11))
    assert usage["input_tokens"] == 99
    assert usage["output_tokens"] == 11
    assert usage["cache_read_tokens"] == 0
    assert usage["source"] == "llamacpp"


def test_usage_from_payload_missing_usage_zeroes_with_source() -> None:
    usage = llamacpp._usage_from_payload({"choices": []})
    assert usage["input_tokens"] == 0
    assert usage["output_tokens"] == 0
    assert usage["source"] == "llamacpp"


def test_usage_from_payload_bool_token_counts_rejected() -> None:
    """bool is a subclass of int; True/False MUST NOT become 1/0 in the
    cost ledger (mirror subprocess_runner's guard)."""
    payload = {"usage": {"prompt_tokens": True, "completion_tokens": False}}
    usage = llamacpp._usage_from_payload(payload)
    assert usage["input_tokens"] == 0
    assert usage["output_tokens"] == 0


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
    """Retryable codes: first call raises; second returns 200."""
    captured: list[urllib.request.Request] = []
    _install_urlopen(
        monkeypatch,
        [_make_http_error(code, reason), _canned_response(content="ok-after-retry")],
        captured,
    )
    result = LlamaCppAdapter().invoke(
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
    """4xx outside the rate-shape allowlist surfaces immediately as a
    non-zero RoleResult (exit_code=1). Exactly one urlopen call."""
    captured: list[urllib.request.Request] = []
    _install_urlopen(monkeypatch, [_make_http_error(code, "Client Error")], captured)
    result = LlamaCppAdapter().invoke(
        "triage", "p", assignment=assignment, cwd=tmp_path, timeout_s=10
    )
    assert result.exit_code == 1
    assert str(code) in result.stderr
    assert len(captured) == 1


def test_invoke_retries_on_url_error_then_exhausts(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, assignment: RoleAssignment
) -> None:
    """URLError (e.g. llama-server not up yet) is retryable; all 3
    attempts fail -> non-zero RoleResult after the budget is exhausted."""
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
    result = LlamaCppAdapter().invoke(
        "triage", "p", assignment=assignment, cwd=tmp_path, timeout_s=10
    )
    assert result.exit_code != 0
    assert "connection refused" in result.stderr
    assert len(captured) == 3


def test_invoke_retries_on_timeout_error_then_succeeds(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, assignment: RoleAssignment
) -> None:
    """TimeoutError on first attempt is retryable; second succeeds."""
    captured: list[urllib.request.Request] = []
    _install_urlopen(
        monkeypatch,
        [TimeoutError("socket timeout"), _canned_response(content="late-but-fine")],
        captured,
    )
    result = LlamaCppAdapter().invoke(
        "triage", "p", assignment=assignment, cwd=tmp_path, timeout_s=10
    )
    assert result.exit_code == 0
    assert result.stdout == "late-but-fine"
    assert len(captured) == 2


# ---------------------------------------------------------------------------
# Malformed response handling
# ---------------------------------------------------------------------------


def test_invoke_returns_error_result_on_malformed_json(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, assignment: RoleAssignment
) -> None:
    """Garbage bytes -> JSONDecodeError caught and surfaced as a non-zero
    RoleResult, NOT propagated to the workflow caller."""
    _install_urlopen(monkeypatch, [b"not valid json {{{"])
    result = LlamaCppAdapter().invoke(
        "triage", "p", assignment=assignment, cwd=tmp_path, timeout_s=10
    )
    assert result.exit_code == 1
    assert "JSONDecodeError" in result.stderr


def test_invoke_returns_error_result_on_non_object_json(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, assignment: RoleAssignment
) -> None:
    """Valid JSON but not an object (an array) -> RuntimeError inside
    ``_post_with_retry`` then caught in ``invoke``."""
    _install_urlopen(monkeypatch, [b"[]"])
    result = LlamaCppAdapter().invoke(
        "triage", "p", assignment=assignment, cwd=tmp_path, timeout_s=10
    )
    assert result.exit_code == 1
    assert "not a JSON object" in result.stderr


def test_invoke_handles_empty_choices(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, assignment: RoleAssignment
) -> None:
    """``choices: []`` -> non-zero RoleResult with a clear stderr signal."""
    body = {"choices": [], "usage": {"prompt_tokens": 5, "completion_tokens": 0}}
    _install_urlopen(monkeypatch, [body])
    result = LlamaCppAdapter().invoke(
        "triage", "p", assignment=assignment, cwd=tmp_path, timeout_s=10
    )
    assert result.exit_code == 1
    assert result.stdout == ""
    assert "empty choices" in result.stderr


def test_invoke_handles_missing_usage_block(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, assignment: RoleAssignment
) -> None:
    """A response without ``usage`` MUST NOT crash; token counts zero,
    ``source="llamacpp"`` preserved so the cost row is well-formed."""
    body = {
        "choices": [
            {
                "index": 0,
                "message": {"role": "assistant", "content": "no-usage-here"},
                "finish_reason": "stop",
            }
        ],
    }
    _install_urlopen(monkeypatch, [body])
    result = LlamaCppAdapter().invoke(
        "triage", "p", assignment=assignment, cwd=tmp_path, timeout_s=10
    )
    assert result.exit_code == 0
    assert result.stdout == "no-usage-here"
    assert result.token_usage is not None
    assert result.token_usage["input_tokens"] == 0
    assert result.token_usage["source"] == "llamacpp"


# ---------------------------------------------------------------------------
# Param overrides
# ---------------------------------------------------------------------------


def test_invoke_honors_temperature_and_max_tokens_overrides(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """assignment.params overrides the (0.0, 8192) defaults."""
    assignment = RoleAssignment(
        provider="llamacpp",
        model_id="qwen3-35b-vl",
        params={"temperature": 0.5, "max_tokens": 1024},
    )
    captured: list[urllib.request.Request] = []
    _install_urlopen(monkeypatch, [_canned_response()], captured)
    LlamaCppAdapter().invoke("triage", "p", assignment=assignment, cwd=tmp_path, timeout_s=10)
    body = json.loads(captured[0].data)  # type: ignore[arg-type]
    assert body["model"] == "qwen3-35b-vl"
    assert body["temperature"] == 0.5
    assert body["max_tokens"] == 1024


# ---------------------------------------------------------------------------
# Protocol-required kwargs the adapter accepts and ignores
# ---------------------------------------------------------------------------


def test_invoke_accepts_and_ignores_claude_bin_kwarg(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, assignment: RoleAssignment
) -> None:
    """``claude_bin`` is on the Protocol for AnthropicCliAdapter; this
    adapter accepts-and-ignores it (must not crash)."""
    _install_urlopen(monkeypatch, [_canned_response()])
    result = LlamaCppAdapter().invoke(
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
    ``exit_codes.json`` are written -- mirrors subprocess_runner."""
    from void_furnace import run_dir as run_dir_mod

    _install_urlopen(monkeypatch, [_canned_response(content="logged-text")])
    run_dir = run_dir_mod.init(
        runs_dir=tmp_path,
        run_id="01TESTRUNIDLLAMACPP00000",
        issue_number=999,
        role="triage",
    )
    LlamaCppAdapter().invoke(
        "triage",
        "p",
        assignment=assignment,
        cwd=tmp_path,
        timeout_s=10,
        run_dir=run_dir,
    )
    transcript_path = run_dir.path / "transcripts" / "triage.log"
    assert transcript_path.exists()
    assert "logged-text" in transcript_path.read_text(encoding="utf-8")
    assert run_dir.exit_codes_path.exists()
    exit_codes = json.loads(run_dir.exit_codes_path.read_text(encoding="utf-8"))
    assert exit_codes.get("triage") == 0


# ---------------------------------------------------------------------------
# Protocol satisfaction
# ---------------------------------------------------------------------------


def test_llamacpp_adapter_satisfies_model_client_protocol() -> None:
    """@runtime_checkable Protocol structural check + provider invariant."""
    adapter = LlamaCppAdapter()
    assert isinstance(adapter, ModelClient)
    assert adapter.provider == "llamacpp"


# ---------------------------------------------------------------------------
# Retry-budget deadline guard + endpoint-resolution fallbacks
# ---------------------------------------------------------------------------


def test_invoke_retry_respects_total_timeout_budget(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, assignment: RoleAssignment
) -> None:
    """Cumulative wall-clock for all retry attempts MUST be capped by the
    caller's ``timeout_s``. Drive a fake monotonic clock so the deadline-
    remaining check trips the early-exit branch in ``_post_with_retry``
    BEFORE the attempt budget (3) is spent -- a distinct exit condition
    from attempt-count exhaustion (mirrors test_openrouter's budget test).
    """
    clock = {"t": 0.0}

    def fake_monotonic() -> float:
        return clock["t"]

    def fake_sleep(_s: float) -> None:
        # Advance the clock past the deadline so attempt 2 never runs.
        clock["t"] = 100.0

    monkeypatch.setattr(llamacpp.time, "monotonic", fake_monotonic)
    monkeypatch.setattr(llamacpp.time, "sleep", fake_sleep)

    captured: list[urllib.request.Request] = []
    _install_urlopen(
        monkeypatch,
        [
            urllib.error.URLError("first attempt fails"),
            # The deadline guard should exit BEFORE these are consumed.
            _canned_response(content="should-not-reach"),
            _canned_response(content="should-not-reach"),
        ],
        captured,
    )
    result = LlamaCppAdapter().invoke(
        "triage", "p", assignment=assignment, cwd=tmp_path, timeout_s=5
    )
    assert result.exit_code != 0
    assert "first attempt fails" in result.stderr
    # Exactly one urlopen call: the deadline tripped before attempt 2.
    assert len(captured) == 1


def test_resolve_endpoint_falls_back_on_malformed_params() -> None:
    """Defensive operator-config path: an empty ``host`` and a non-numeric
    ``port`` fall back to the defaults instead of producing a malformed URL.
    """
    url = llamacpp._resolve_endpoint({"host": "", "port": "not-a-number"})
    assert url == "http://127.0.0.1:8080/v1/chat/completions"
    # A valid int port with default host still resolves correctly.
    url2 = llamacpp._resolve_endpoint({"port": 9999})
    assert url2 == "http://127.0.0.1:9999/v1/chat/completions"
