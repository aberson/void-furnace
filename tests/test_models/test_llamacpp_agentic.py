"""Tests for LlamaCppAgenticAdapter -- Phase OMR Step 4.

The open-coder agentic adapter drives a write_file + run_bash tool-use
loop on a LOCAL llama.cpp ``llama-server`` via the OpenAI-compatible
``/v1/chat/completions`` endpoint. These tests STUB the chat transport
with scripted responses (or stub ``urllib.request.urlopen`` for the
real-parse tests) so the suite runs the full loop with NO live model and
NO network (deterministic in CI).

The provider-agnostic tool machinery (path-confined write_file, run_bash
+ process-tree kill, the text-tool-call recovery heuristic) is shared
verbatim with the Ollama agentic adapter and is covered exhaustively by
``tests/test_models/test_ollama_agentic.py``; these tests focus on what
is DIFFERENT here -- the OpenAI wire surface:

  1. Integration through ``get_client`` writing files in a temp cwd.
  2. ``max_tokens`` (+ ``num_ctx`` / ``batch`` when params set them)
     appear in the request body.
  3. OpenAI ``tool_calls`` (``arguments`` as a JSON STRING) parsed +
     dispatched; tool results carry the matching ``tool_call_id``.
  4. The text-tool-call recovery STILL fires; synthesized
     ``tool_call_id`` linkage is consistent.
  5. OpenAI ``usage`` mapping -> token counts + ``source="llamacpp-
     agentic-*"``; cost ledger pins ``usd_signal=0``.
  6. Transport / parse failure -> non-zero RoleResult (no tick crash).
  7. The real transport (``urlopen``) parses the OpenAI ``choices[0].
     message`` + ``usage`` shape and threads ``body_extras`` into the
     request body.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from void_furnace.cost import CostLedger
from void_furnace.models import (
    LlamaCppAgenticAdapter,
    ModelClient,
    RoleAssignment,
    llamacpp_agentic,
)
from void_furnace.models.protocol import KNOWN_PROVIDERS, Provider
from void_furnace.run_dir import RunDir

# ---------------------------------------------------------------------------
# Scripted-transport test seam
# ---------------------------------------------------------------------------


def _assistant(content: str = "", tool_calls: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    """Build a scripted assistant ``message`` block (the OpenAI
    ``choices[0].message`` shape the adapter receives from the transport)."""
    msg: dict[str, Any] = {"role": "assistant", "content": content}
    if tool_calls is not None:
        msg["tool_calls"] = tool_calls
    return msg


def _openai_tool_call(name: str, arguments: Any, call_id: str = "call_abc") -> dict[str, Any]:
    """Build a scripted OpenAI ``tool_calls`` entry.

    OpenAI ``arguments`` is a JSON STRING; pass a dict and it is dumped,
    or pass a raw string to exercise the malformed/string-passthrough
    path. Each call carries an ``id`` (the load-bearing tool_call_id).
    """
    args = arguments if isinstance(arguments, str) else json.dumps(arguments)
    return {
        "id": call_id,
        "type": "function",
        "function": {"name": name, "arguments": args},
    }


class _ScriptedTransport:
    """Module-shaped stub for ``_default_chat_transport``.

    Returns scripted ``(message, input_tokens, output_tokens)`` tuples in
    order, recording each call's args (including ``body_extras``) so tests
    can assert the wire shape the adapter sent.
    """

    def __init__(self, turns: list[tuple[dict[str, Any], int, int]]) -> None:
        self._turns = turns
        self.calls: list[dict[str, Any]] = []

    def __call__(
        self,
        endpoint: str,
        model: str,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
        temperature: float,
        timeout_s: int,
        body_extras: dict[str, Any],
    ) -> tuple[dict[str, Any], int, int]:
        # Snapshot the messages list (the adapter mutates it across turns).
        self.calls.append(
            {
                "endpoint": endpoint,
                "model": model,
                "messages": [dict(m) for m in messages],
                "tools": tools,
                "temperature": temperature,
                "timeout_s": timeout_s,
                "body_extras": dict(body_extras),
            }
        )
        idx = len(self.calls) - 1
        if idx >= len(self._turns):
            return _assistant("done (unscripted overflow)"), 0, 0
        return self._turns[idx]


def _install_transport(monkeypatch: pytest.MonkeyPatch, transport: Callable[..., Any]) -> None:
    monkeypatch.setattr(llamacpp_agentic, "_default_chat_transport", transport)


# ---------------------------------------------------------------------------
# 1. Protocol satisfaction + factory integration
# ---------------------------------------------------------------------------


def test_adapter_satisfies_model_client_protocol() -> None:
    adapter = LlamaCppAgenticAdapter()
    assert isinstance(adapter, ModelClient)
    assert adapter.provider == "llamacpp_agentic"


def test_provider_enum_and_known_providers_include_llamacpp_agentic() -> None:
    assert Provider.LLAMACPP_AGENTIC.value == "llamacpp_agentic"
    assert "llamacpp_agentic" in KNOWN_PROVIDERS
    assert "llamacpp_agentic" in Provider


def test_factory_returns_and_caches_adapter() -> None:
    from void_furnace.models import get_client
    from void_furnace.models.factory import _reset_cache_for_tests

    _reset_cache_for_tests()
    ra = RoleAssignment(provider="llamacpp_agentic", model_id="qwen3-coder-30b")
    client = get_client(ra)
    assert isinstance(client, LlamaCppAgenticAdapter)
    assert client.provider == "llamacpp_agentic"
    # Same-provider re-dispatch (different model_id) returns the cached adapter.
    again = get_client(RoleAssignment(provider="llamacpp_agentic", model_id="qwen3-35b-vl"))
    assert again is client


def test_integration_through_get_client_writes_files_via_production_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Integration test through the production entry point ``get_client``:
    a scripted multi-tool turn writes files in a temp cwd via the real
    factory-dispatched adapter (not a hand-built instance)."""
    from void_furnace.models import get_client
    from void_furnace.models.factory import _reset_cache_for_tests

    _reset_cache_for_tests()
    turns = [
        (
            _assistant(
                "writing then testing",
                [
                    _openai_tool_call(
                        "write_file",
                        {"path": "calc.py", "content": "def add(a, b):\n    return a + b\n"},
                        call_id="call_w1",
                    ),
                    _openai_tool_call("run_bash", {"cmd": "echo built"}, call_id="call_b1"),
                ],
            ),
            50,
            20,
        ),
        (_assistant("all done"), 5, 5),
    ]
    transport = _ScriptedTransport(turns)
    _install_transport(monkeypatch, transport)

    client = get_client(RoleAssignment(provider="llamacpp_agentic", model_id="qwen3-coder-30b"))
    result = client.invoke(
        "coder",
        "Build calc.add() and test it.",
        assignment=RoleAssignment(provider="llamacpp_agentic", model_id="qwen3-coder-30b"),
        cwd=tmp_path,
        timeout_s=30,
    )

    calc = tmp_path / "calc.py"
    assert calc.exists()
    assert calc.read_text(encoding="utf-8") == "def add(a, b):\n    return a + b\n"
    assert "TOOL CALL" in result.stdout
    assert result.exit_code == 0
    assert result.killed is False
    # Tokens summed across turns (50+5 in, 20+5 out).
    assert result.token_usage is not None
    assert result.token_usage["input_tokens"] == 55
    assert result.token_usage["output_tokens"] == 25


# ---------------------------------------------------------------------------
# 2. max_tokens / num_ctx / batch threaded into the request body
# ---------------------------------------------------------------------------


def test_default_max_tokens_in_request_body(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The LOAD-BEARING fix: even with no params, the request body carries
    a generous default ``max_tokens`` (8192) -- the Ollama adapter never
    sent a generation cap at all."""
    transport = _ScriptedTransport([(_assistant("done"), 1, 1)])
    _install_transport(monkeypatch, transport)
    adapter = LlamaCppAgenticAdapter()
    assignment = RoleAssignment(provider="llamacpp_agentic", model_id="m")
    adapter.invoke("coder", "p", assignment=assignment, cwd=tmp_path, timeout_s=10)
    extras = transport.calls[0]["body_extras"]
    assert extras["max_tokens"] == 8192
    # num_ctx / batch are NOT present unless params set them.
    assert "num_ctx" not in extras
    assert "batch" not in extras


def test_params_max_tokens_num_ctx_batch_in_request_body(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``max_tokens`` (override), ``num_ctx`` and ``batch`` from params all
    appear in the request body extras."""
    transport = _ScriptedTransport([(_assistant("done"), 1, 1)])
    _install_transport(monkeypatch, transport)
    adapter = LlamaCppAgenticAdapter()
    assignment = RoleAssignment(
        provider="llamacpp_agentic",
        model_id="m",
        params={"max_tokens": 4096, "num_ctx": 32768, "batch": 512},
    )
    adapter.invoke("coder", "p", assignment=assignment, cwd=tmp_path, timeout_s=10)
    extras = transport.calls[0]["body_extras"]
    assert extras["max_tokens"] == 4096
    assert extras["num_ctx"] == 32768
    assert extras["batch"] == 512


def test_num_predict_aliases_max_tokens(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """``num_predict`` is accepted as a fallback alias for ``max_tokens``
    (so a v3-style ollama params block still caps generation here)."""
    transport = _ScriptedTransport([(_assistant("done"), 1, 1)])
    _install_transport(monkeypatch, transport)
    adapter = LlamaCppAgenticAdapter()
    assignment = RoleAssignment(
        provider="llamacpp_agentic", model_id="m", params={"num_predict": 2048}
    )
    adapter.invoke("coder", "p", assignment=assignment, cwd=tmp_path, timeout_s=10)
    assert transport.calls[0]["body_extras"]["max_tokens"] == 2048


def test_malformed_max_tokens_falls_back_to_default(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A non-positive / bool max_tokens falls back to the 8192 default so a
    TOML typo can't disable the generation cap."""
    transport = _ScriptedTransport([(_assistant("done"), 1, 1)])
    _install_transport(monkeypatch, transport)
    adapter = LlamaCppAgenticAdapter()
    assignment = RoleAssignment(
        provider="llamacpp_agentic", model_id="m", params={"max_tokens": -10}
    )
    adapter.invoke("coder", "p", assignment=assignment, cwd=tmp_path, timeout_s=10)
    assert transport.calls[0]["body_extras"]["max_tokens"] == 8192


def test_malformed_num_ctx_dropped_not_malformed_body(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A malformed ``num_ctx`` (non-int / non-positive) is simply dropped
    -- it never produces a malformed request field."""
    transport = _ScriptedTransport([(_assistant("done"), 1, 1)])
    _install_transport(monkeypatch, transport)
    adapter = LlamaCppAgenticAdapter()
    assignment = RoleAssignment(
        provider="llamacpp_agentic", model_id="m", params={"num_ctx": 0, "batch": -1}
    )
    adapter.invoke("coder", "p", assignment=assignment, cwd=tmp_path, timeout_s=10)
    extras = transport.calls[0]["body_extras"]
    assert "num_ctx" not in extras
    assert "batch" not in extras


# ---------------------------------------------------------------------------
# 3. OpenAI tool_calls (arguments as JSON STRING) + tool_call_id linkage
# ---------------------------------------------------------------------------


def test_openai_tool_calls_json_string_args_parsed_and_dispatched(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """OpenAI ``arguments`` is a JSON STRING (not a dict); the adapter
    parses it via the shared ``_coerce_args`` and dispatches the tool."""
    turns = [
        (
            _assistant(
                "writing",
                [
                    _openai_tool_call(
                        "write_file",
                        {"path": "j.py", "content": "J = 1\n"},
                        call_id="call_json",
                    )
                ],
            ),
            1,
            1,
        ),
        (_assistant("done"), 0, 0),
    ]
    _install_transport(monkeypatch, _ScriptedTransport(turns))
    adapter = LlamaCppAgenticAdapter()
    assignment = RoleAssignment(provider="llamacpp_agentic", model_id="m")
    adapter.invoke("coder", "p", assignment=assignment, cwd=tmp_path, timeout_s=10)
    j = tmp_path / "j.py"
    assert j.exists()
    assert j.read_text(encoding="utf-8") == "J = 1\n"


def test_tool_result_carries_matching_tool_call_id(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """OpenAI requires each tool result to echo the call's id via
    ``tool_call_id``. The follow-up turn's history must carry a
    ``role:tool`` message whose ``tool_call_id`` matches the structured
    call's ``id``."""
    turns = [
        (
            _assistant(
                "running",
                [_openai_tool_call("run_bash", {"cmd": "echo hi"}, call_id="call_xyz")],
            ),
            1,
            1,
        ),
        (_assistant("done"), 0, 0),
    ]
    transport = _ScriptedTransport(turns)
    _install_transport(monkeypatch, transport)
    adapter = LlamaCppAgenticAdapter()
    assignment = RoleAssignment(provider="llamacpp_agentic", model_id="m")
    adapter.invoke("coder", "p", assignment=assignment, cwd=tmp_path, timeout_s=10)

    second = transport.calls[1]["messages"]
    tool_msgs = [m for m in second if m.get("role") == "tool"]
    assert tool_msgs, "no tool result fed back to the model"
    assert tool_msgs[0]["tool_call_id"] == "call_xyz"


def test_missing_call_id_gets_synthesized_stable_id(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A structured tool_call with NO ``id`` still produces a tool result
    with a synthesized stable ``tool_call_id`` (the loop never emits a
    tool result without one -- OpenAI rejects that)."""
    no_id_call = {
        "type": "function",
        "function": {"name": "run_bash", "arguments": json.dumps({"cmd": "echo hi"})},
    }
    turns = [
        (_assistant("running", [no_id_call]), 1, 1),
        (_assistant("done"), 0, 0),
    ]
    transport = _ScriptedTransport(turns)
    _install_transport(monkeypatch, transport)
    adapter = LlamaCppAgenticAdapter()
    assignment = RoleAssignment(provider="llamacpp_agentic", model_id="m")
    adapter.invoke("coder", "p", assignment=assignment, cwd=tmp_path, timeout_s=10)

    second = transport.calls[1]["messages"]
    tool_msgs = [m for m in second if m.get("role") == "tool"]
    assert tool_msgs
    tcid = tool_msgs[0]["tool_call_id"]
    assert isinstance(tcid, str) and tcid  # non-empty synthesized id
    # Linkage consistency: the assistant turn must DECLARE the same synthesized
    # id the tool result references (a tool result referencing an id the
    # assistant never made is rejected by strict OpenAI servers). The fallback
    # id is back-filled into the assistant turn, not only the result.
    assistant_turns = [m for m in second if m.get("role") == "assistant"]
    assert assistant_turns and assistant_turns[-1].get("tool_calls")
    assert assistant_turns[-1]["tool_calls"][0]["id"] == tcid


# ---------------------------------------------------------------------------
# 4. Text-tool-call recovery (defense-in-depth) + synthesized id linkage
# ---------------------------------------------------------------------------


def test_text_tool_call_recovery_still_fires_and_writes_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The llama.cpp tool-call parser is reported flaky on Qwen3.x-35B; the
    text-recovery must still fire when a turn carries NO structured
    tool_calls but the content BEGINS with a tool-call JSON blob."""
    blob = (
        '{"name": "write_file", "arguments": '
        '{"path": "ui.py", "content": "import streamlit as st\\nst.title(\\"Calc\\")\\n"}}'
    )
    turns = [
        (_assistant(blob), 4096, 135),  # text tool call, NO structured tool_calls
        (_assistant("done, wrote the file"), 5, 5),
    ]
    transport = _ScriptedTransport(turns)
    _install_transport(monkeypatch, transport)
    adapter = LlamaCppAgenticAdapter()
    assignment = RoleAssignment(provider="llamacpp_agentic", model_id="qwen3-coder-30b")
    result = adapter.invoke(
        "coder", "Build the UI.", assignment=assignment, cwd=tmp_path, timeout_s=10
    )

    ui = tmp_path / "ui.py"
    assert ui.exists(), "recovery failed: no diff produced"
    assert ui.read_text(encoding="utf-8") == 'import streamlit as st\nst.title("Calc")\n'
    assert "recovered 1 tool call(s) from message content" in result.stdout
    assert result.exit_code == 0


def test_recovered_text_call_id_linkage_is_consistent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A recovered-from-text call has no OpenAI ``id``; the adapter
    synthesizes a stable one and attaches it to BOTH the injected
    assistant ``tool_calls`` entry AND the matching tool result so the
    linkage stays consistent."""
    blob = '{"name": "write_file", "arguments": {"path": "a.py", "content": "A = 1\\n"}}'
    turns = [(_assistant(blob), 2, 2), (_assistant("done"), 0, 0)]
    transport = _ScriptedTransport(turns)
    _install_transport(monkeypatch, transport)
    adapter = LlamaCppAgenticAdapter()
    assignment = RoleAssignment(provider="llamacpp_agentic", model_id="m")
    adapter.invoke("coder", "p", assignment=assignment, cwd=tmp_path, timeout_s=10)

    second = transport.calls[1]["messages"]
    assistant_turns = [m for m in second if m.get("role") == "assistant"]
    assert assistant_turns and assistant_turns[-1].get("tool_calls")
    injected_id = assistant_turns[-1]["tool_calls"][0]["id"]
    tool_msgs = [m for m in second if m.get("role") == "tool"]
    assert tool_msgs
    # The injected assistant tool_call id and the tool result id MATCH.
    assert tool_msgs[0]["tool_call_id"] == injected_id
    assert injected_id.startswith("call_recovered_")


def test_recovered_text_call_carries_openai_type_function(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A recovered-from-text tool call, re-injected into the assistant turn,
    MUST declare OpenAI's required ``type: "function"``. Without it the NEXT
    turn re-sends the assistant message to llama-server's strict
    ``/v1/chat/completions`` parser missing a required field (a 400 -- on
    exactly the flaky-parser path recovery exists to rescue). Invisible until
    asserted because the transport is mocked."""
    blob = '{"name": "write_file", "arguments": {"path": "a.py", "content": "A = 1\\n"}}'
    turns = [(_assistant(blob), 2, 2), (_assistant("done"), 0, 0)]
    transport = _ScriptedTransport(turns)
    _install_transport(monkeypatch, transport)
    adapter = LlamaCppAgenticAdapter()
    assignment = RoleAssignment(provider="llamacpp_agentic", model_id="m")
    adapter.invoke("coder", "p", assignment=assignment, cwd=tmp_path, timeout_s=10)

    second = transport.calls[1]["messages"]
    assistant_turns = [m for m in second if m.get("role") == "assistant"]
    assert assistant_turns and assistant_turns[-1].get("tool_calls")
    injected = assistant_turns[-1]["tool_calls"][0]
    # OpenAI's required field is present on the recovered call...
    assert injected["type"] == "function"
    # ...alongside the synthesized id linkage (both must survive together).
    assert injected["id"].startswith("call_recovered_")


def test_recovery_suppressed_when_structured_tool_calls_present(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Recovery is gated on the ABSENCE of structured tool_calls. When a turn
    carries a structured call AND its content also begins with a JSON blob,
    only the structured call runs -- the text blob must NOT be re-executed
    (no double-fire)."""
    blob_content = (
        '{"name": "write_file", "arguments": {"path": "from_text.py", "content": "X=1\\n"}}'
    )
    turns = [
        (
            _assistant(
                blob_content,
                [_openai_tool_call("write_file", {"path": "from_struct.py", "content": "Y=2\n"})],
            ),
            5,
            5,
        ),
        (_assistant("done"), 0, 0),
    ]
    transport = _ScriptedTransport(turns)
    _install_transport(monkeypatch, transport)
    adapter = LlamaCppAgenticAdapter()
    assignment = RoleAssignment(provider="llamacpp_agentic", model_id="m")
    result = adapter.invoke("coder", "p", assignment=assignment, cwd=tmp_path, timeout_s=10)

    # The structured call ran; the text blob did NOT (recovery suppressed).
    assert (tmp_path / "from_struct.py").exists()
    assert not (tmp_path / "from_text.py").exists()
    assert "recovered" not in result.stdout


def test_narrated_call_in_prose_not_re_executed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A summary that narrates a call already made (prose first) must NOT be
    re-executed -- the shared conservative recovery requires content to
    BEGIN with the call."""
    sentinel = "PWNED.txt"
    narrated = (
        'Done. I already ran {"name": "run_bash", "arguments": '
        '{"cmd": "echo pwned > ' + sentinel + '"}} successfully.'
    )
    transport = _ScriptedTransport([(_assistant(narrated), 3, 3)])
    _install_transport(monkeypatch, transport)
    adapter = LlamaCppAgenticAdapter()
    assignment = RoleAssignment(provider="llamacpp_agentic", model_id="m")
    result = adapter.invoke("coder", "p", assignment=assignment, cwd=tmp_path, timeout_s=10)
    assert not (tmp_path / sentinel).exists()
    assert len(transport.calls) == 1
    assert "no tool calls" in result.stdout
    assert "recovered" not in result.stdout


# ---------------------------------------------------------------------------
# 5. OpenAI usage mapping + cost ledger pins usd_signal=0
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "in_tokens, out_tokens, expected_source",
    [
        (12, 8, "llamacpp-agentic-token-count"),
        (0, 0, "llamacpp-agentic-unreported"),
    ],
)
def test_token_source(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    in_tokens: int,
    out_tokens: int,
    expected_source: str,
) -> None:
    transport = _ScriptedTransport([(_assistant("done"), in_tokens, out_tokens)])
    _install_transport(monkeypatch, transport)
    result = LlamaCppAgenticAdapter().invoke(
        "coder",
        "p",
        assignment=RoleAssignment(provider="llamacpp_agentic", model_id="m"),
        cwd=tmp_path,
        timeout_s=10,
    )
    assert result.token_usage is not None
    assert result.token_usage["source"] == expected_source
    assert result.token_usage["source"].startswith("llamacpp")


def test_cost_ledger_pins_usd_signal_zero(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """End-to-end: the adapter's token_usage, recorded by CostLedger,
    yields ``usd_signal == 0.0`` because the source starts with
    ``"llamacpp"`` (cost.py's is_local_model branch)."""
    transport = _ScriptedTransport([(_assistant("done"), 1000, 2000)])
    _install_transport(monkeypatch, transport)
    adapter = LlamaCppAgenticAdapter()
    assignment = RoleAssignment(provider="llamacpp_agentic", model_id="qwen3-coder-30b")
    result = adapter.invoke("coder", "p", assignment=assignment, cwd=tmp_path, timeout_s=10)
    assert result.token_usage is not None

    ledger = CostLedger(
        ledger_path=tmp_path / "cost_ledger.jsonl",
        runs_dir=tmp_path / "runs",
        daily_budget_usd=100.0,
    )
    row = ledger.record(
        "coder",
        "run-abc",
        dict(result.token_usage),
        provider="llamacpp_agentic",
        model_id="qwen3-coder-30b",
    )
    assert row["usd_signal"] == 0.0
    assert row["input_tokens"] == 1000
    assert row["output_tokens"] == 2000


# ---------------------------------------------------------------------------
# 6. Transport failure -> non-zero RoleResult (no tick crash)
# ---------------------------------------------------------------------------


def test_transport_failure_yields_nonzero_exit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A transport error on the first turn surfaces as exit_code != 0 with
    the error in stderr -- the loop does not crash the factory tick."""

    def boom(*_args: Any, **_kwargs: Any) -> tuple[dict[str, Any], int, int]:
        import urllib.error

        raise urllib.error.URLError("connection refused")

    _install_transport(monkeypatch, boom)
    adapter = LlamaCppAgenticAdapter()
    assignment = RoleAssignment(provider="llamacpp_agentic", model_id="m")
    result = adapter.invoke("coder", "p", assignment=assignment, cwd=tmp_path, timeout_s=10)
    assert result.exit_code == 1
    assert "transport failed" in result.stderr
    assert "URLError" in result.stderr
    assert result.killed is False


def test_max_iters_cap_terminates_loop(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A model that never stops calling tools is bounded by max_iters."""
    looping = (
        _assistant("again", [_openai_tool_call("run_bash", {"cmd": "echo loop"})]),
        2,
        2,
    )
    transport = _ScriptedTransport([looping] * 10)
    _install_transport(monkeypatch, transport)
    adapter = LlamaCppAgenticAdapter()
    assignment = RoleAssignment(provider="llamacpp_agentic", model_id="m", params={"max_iters": 3})
    result = adapter.invoke("coder", "p", assignment=assignment, cwd=tmp_path, timeout_s=10)
    assert len(transport.calls) == 3
    assert "max_iters=3 reached" in result.stdout
    assert result.exit_code == 0


def test_invoke_accepts_and_ignores_claude_bin(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``claude_bin`` is Anthropic-specific; accepted-and-ignored."""
    transport = _ScriptedTransport([(_assistant("done"), 1, 1)])
    _install_transport(monkeypatch, transport)
    adapter = LlamaCppAgenticAdapter()
    assignment = RoleAssignment(provider="llamacpp_agentic", model_id="m")
    result = adapter.invoke(
        "coder",
        "p",
        assignment=assignment,
        cwd=tmp_path,
        timeout_s=10,
        claude_bin="/fake/claude",
    )
    assert result.exit_code == 0


def test_run_dir_persists_transcript_and_exit_code(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from void_furnace import run_dir as run_dir_mod

    transport = _ScriptedTransport(
        [
            (
                _assistant(
                    "w",
                    [_openai_tool_call("write_file", {"path": "a.py", "content": "A=1\n"})],
                ),
                4,
                2,
            ),
            (_assistant("done"), 1, 1),
        ]
    )
    _install_transport(monkeypatch, transport)

    runs_dir = tmp_path / "runs"
    rd: RunDir = run_dir_mod.init(runs_dir, "run-xyz", issue_number=7, role="coder")

    adapter = LlamaCppAgenticAdapter()
    assignment = RoleAssignment(provider="llamacpp_agentic", model_id="m")
    adapter.invoke(
        "coder",
        "p",
        assignment=assignment,
        cwd=tmp_path,
        timeout_s=10,
        run_dir=rd,
    )

    transcript = rd.transcript_path("coder")
    assert transcript.exists()
    assert "TOOL CALL" in transcript.read_text(encoding="utf-8")
    exit_codes = json.loads(rd.exit_codes_path.read_text(encoding="utf-8"))
    assert exit_codes["coder"] == 0


# ---------------------------------------------------------------------------
# 7. Endpoint resolution (reuses llamacpp._resolve_endpoint)
# ---------------------------------------------------------------------------


def test_default_endpoint_is_local_v1_chat_completions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    transport = _ScriptedTransport([(_assistant("done"), 1, 1)])
    _install_transport(monkeypatch, transport)
    adapter = LlamaCppAgenticAdapter()
    assignment = RoleAssignment(provider="llamacpp_agentic", model_id="m")
    adapter.invoke("coder", "p", assignment=assignment, cwd=tmp_path, timeout_s=10)
    assert transport.calls[0]["endpoint"] == "http://127.0.0.1:8080/v1/chat/completions"


def test_host_port_params_resolve_endpoint(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    transport = _ScriptedTransport([(_assistant("done"), 1, 1)])
    _install_transport(monkeypatch, transport)
    adapter = LlamaCppAgenticAdapter()
    assignment = RoleAssignment(
        provider="llamacpp_agentic",
        model_id="m",
        params={"host": "192.168.1.5", "port": 9090},
    )
    adapter.invoke("coder", "p", assignment=assignment, cwd=tmp_path, timeout_s=10)
    assert transport.calls[0]["endpoint"] == "http://192.168.1.5:9090/v1/chat/completions"


# ---------------------------------------------------------------------------
# 8. Real transport _http_chat_transport (the OpenAI parse seam)
# ---------------------------------------------------------------------------


class _FakeHTTPResponse:
    """Minimal context-manager standing in for ``urlopen``'s return."""

    def __init__(self, body: bytes) -> None:
        self._body = body

    def __enter__(self) -> _FakeHTTPResponse:
        return self

    def __exit__(self, *_exc: object) -> None:
        return None

    def read(self) -> bytes:
        return self._body


def _patch_urlopen(
    monkeypatch: pytest.MonkeyPatch,
    body: bytes,
    captured: list[Any] | None = None,
) -> None:
    import urllib.request

    cap = captured if captured is not None else []

    def fake_urlopen(req: Any, timeout: int | None = None) -> _FakeHTTPResponse:  # noqa: ARG001
        cap.append(req)
        return _FakeHTTPResponse(body)

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)


def test_http_transport_parses_openai_choices_and_usage(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The real transport parses llama-server's OpenAI ``/v1/chat/
    completions`` JSON: ``choices[0].message`` -> message dict, ``usage.
    prompt_tokens`` / ``completion_tokens`` -> token counts. And threads
    ``body_extras`` (max_tokens + num_ctx) into the request body."""
    body = json.dumps(
        {
            "id": "chatcmpl-1",
            "model": "qwen3-coder-30b",
            "choices": [
                {
                    "index": 0,
                    "message": {
                        "role": "assistant",
                        "content": "writing the file",
                        "tool_calls": [
                            {
                                "id": "call_1",
                                "type": "function",
                                "function": {
                                    "name": "write_file",
                                    "arguments": '{"path": "calc.py", "content": "X = 1\\n"}',
                                },
                            }
                        ],
                    },
                    "finish_reason": "tool_calls",
                }
            ],
            "usage": {"prompt_tokens": 123, "completion_tokens": 45, "total_tokens": 168},
        }
    ).encode("utf-8")
    captured: list[Any] = []
    _patch_urlopen(monkeypatch, body, captured)

    msg, inp, out = llamacpp_agentic._http_chat_transport(
        "http://127.0.0.1:8080/v1/chat/completions",
        "qwen3-coder-30b",
        [{"role": "user", "content": "build it"}],
        llamacpp_agentic._TOOLS,
        0.0,
        30,
        {"max_tokens": 8192, "num_ctx": 16384},
    )
    assert msg["content"] == "writing the file"
    assert msg["tool_calls"][0]["function"]["name"] == "write_file"
    assert msg["tool_calls"][0]["id"] == "call_1"
    assert inp == 123
    assert out == 45

    # body_extras + OpenAI top-level shape land in the request body.
    sent = json.loads(captured[0].data)
    assert sent["model"] == "qwen3-coder-30b"
    assert sent["temperature"] == 0.0
    assert sent["max_tokens"] == 8192
    assert sent["num_ctx"] == 16384
    assert sent["stream"] is False
    # temperature is TOP-LEVEL (OpenAI), NOT nested under options (Ollama).
    assert "options" not in sent


def test_http_transport_missing_choices_yields_empty_message(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An empty ``choices`` array -> ``{}`` message (loop terminates), but
    usage is still parsed."""
    body = json.dumps(
        {"choices": [], "usage": {"prompt_tokens": 7, "completion_tokens": 3}}
    ).encode("utf-8")
    _patch_urlopen(monkeypatch, body)
    msg, inp, out = llamacpp_agentic._http_chat_transport(
        "http://127.0.0.1:8080/v1/chat/completions", "m", [], [], 0.0, 10, {"max_tokens": 8192}
    )
    assert msg == {}
    assert inp == 7
    assert out == 3


def test_http_transport_bool_token_counts_coerce_to_zero(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A JSON ``true`` in a token field must NOT count as 1 token."""
    body = json.dumps(
        {
            "choices": [{"message": {"role": "assistant", "content": "x"}}],
            "usage": {"prompt_tokens": True, "completion_tokens": False},
        }
    ).encode("utf-8")
    _patch_urlopen(monkeypatch, body)
    _msg, inp, out = llamacpp_agentic._http_chat_transport(
        "http://127.0.0.1:8080/v1/chat/completions", "m", [], [], 0.0, 10, {"max_tokens": 8192}
    )
    assert inp == 0
    assert out == 0


def test_http_transport_non_dict_response_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    """A non-object top-level JSON response raises RuntimeError (the loop
    catches it and surfaces a non-zero exit)."""
    body = json.dumps([1, 2, 3]).encode("utf-8")
    _patch_urlopen(monkeypatch, body)
    with pytest.raises(RuntimeError):
        llamacpp_agentic._http_chat_transport(
            "http://127.0.0.1:8080/v1/chat/completions", "m", [], [], 0.0, 10, {"max_tokens": 8192}
        )


def test_real_transport_through_invoke_writes_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Real urlopen stub: OpenAI tool_call (arguments as JSON STRING) flows
    through invoke and writes the file end-to-end."""
    import urllib.request

    bodies = iter(
        [
            json.dumps(
                {
                    "choices": [
                        {
                            "message": {
                                "role": "assistant",
                                "content": "",
                                "tool_calls": [
                                    {
                                        "id": "call_w",
                                        "type": "function",
                                        "function": {
                                            "name": "write_file",
                                            "arguments": '{"path": "r.py", "content": "R = 1\\n"}',
                                        },
                                    }
                                ],
                            }
                        }
                    ],
                    "usage": {"prompt_tokens": 10, "completion_tokens": 5},
                }
            ).encode(),
            json.dumps(
                {
                    "choices": [{"message": {"role": "assistant", "content": "done"}}],
                    "usage": {"prompt_tokens": 2, "completion_tokens": 1},
                }
            ).encode(),
        ]
    )
    monkeypatch.setattr(
        urllib.request, "urlopen", lambda _req, timeout=None: _FakeHTTPResponse(next(bodies))
    )

    result = LlamaCppAgenticAdapter().invoke(
        "coder",
        "build r",
        assignment=RoleAssignment(provider="llamacpp_agentic", model_id="qwen3-coder-30b"),
        cwd=tmp_path,
        timeout_s=30,
    )

    assert (tmp_path / "r.py").read_text(encoding="utf-8") == "R = 1\n"
    assert result.exit_code == 0
