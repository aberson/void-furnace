"""Tests for OllamaAgenticAdapter -- Phase OSS Step 9.

The agentic open-coder adapter drives a write_file + run_bash tool-use
loop on a local Ollama model via ``/api/chat`` function calling. These
tests STUB the chat transport with scripted responses so the suite runs
the full loop with NO live model and NO network (deterministic in CI).

Coverage:

  1. Protocol satisfaction + provider tag.
  2. Edit -> observe -> repeat: scripted turn 1 (write_file + run_bash)
     -> turn 2 (write_file fix + run_bash) -> turn 3 (no tool_calls =
     done). Asserts the tools executed (files landed, bash ran) and the
     loop terminated on the no-tool-calls turn.
  3. write_file path-confinement: refuses ``../`` escapes and absolute
     paths outside ``cwd``.
  4. run_bash runs IN ``cwd`` with the supplied timeout.
  5. Termination on BOTH no-tool-calls AND the ``max_iters`` cap.
  6. RoleResult shape; token_usage["source"] starts with "ollama";
     cost ledger pins usd_signal=0 for the adapter's source tag.
  7. claude_bin accepted-and-ignored (Protocol tolerance).
  8. Factory: get_client returns OllamaAgenticAdapter, cached;
     Provider / KNOWN_PROVIDERS include ollama_agentic.
  9. Malformed tool-args tolerated (dict + JSON-string + garbage forms).
 10. Transport failure -> non-zero exit_code, error in stderr.
 11. run_dir threaded through (best-effort transcript + exit-code write).
 12. params: max_iters / temperature / host / endpoint resolution.
"""

from __future__ import annotations

import json
import os
import sys
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from void_furnace.cost import CostLedger
from void_furnace.models import (
    ModelClient,
    OllamaAgenticAdapter,
    RoleAssignment,
    ollama_agentic,
)
from void_furnace.models.protocol import KNOWN_PROVIDERS, Provider
from void_furnace.run_dir import RunDir
from void_furnace.types import RoleResult

# ---------------------------------------------------------------------------
# Scripted-transport test seam
# ---------------------------------------------------------------------------


def _assistant(content: str = "", tool_calls: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    """Build a scripted ``message`` block (Ollama's response shape)."""
    msg: dict[str, Any] = {"role": "assistant", "content": content}
    if tool_calls is not None:
        msg["tool_calls"] = tool_calls
    return msg


def _tool_call(name: str, arguments: Any) -> dict[str, Any]:
    """Build a scripted ``tool_calls`` entry."""
    return {"function": {"name": name, "arguments": arguments}}


class _ScriptedTransport:
    """Module-shaped stub for ``_default_chat_transport``.

    Returns scripted ``(message, input_tokens, output_tokens)`` tuples in
    order, recording each call's args so tests can assert the wire shape
    the adapter sent. Mirrors the ``_RecordingLocalRunner`` pattern from
    test_ollama.py.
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
        options: dict[str, Any],
        timeout_s: int,
    ) -> tuple[dict[str, Any], int, int]:
        # Snapshot the messages list (the adapter mutates it across turns).
        self.calls.append(
            {
                "endpoint": endpoint,
                "model": model,
                "messages": [dict(m) for m in messages],
                "tools": tools,
                "options": options,
                "timeout_s": timeout_s,
            }
        )
        idx = len(self.calls) - 1
        if idx >= len(self._turns):
            # Defensive: a test that under-scripted hit one turn too many.
            # Return a terminal (no-tool-calls) turn so the loop stops
            # rather than IndexError-ing.
            return _assistant("done (unscripted overflow)"), 0, 0
        return self._turns[idx]


def _install_transport(monkeypatch: pytest.MonkeyPatch, transport: Callable[..., Any]) -> None:
    monkeypatch.setattr(ollama_agentic, "_default_chat_transport", transport)


# ---------------------------------------------------------------------------
# 1. Protocol satisfaction
# ---------------------------------------------------------------------------


def test_adapter_satisfies_model_client_protocol() -> None:
    adapter = OllamaAgenticAdapter()
    assert isinstance(adapter, ModelClient)
    assert adapter.provider == "ollama_agentic"


# ---------------------------------------------------------------------------
# 2. Edit -> observe -> repeat
# ---------------------------------------------------------------------------


def test_edit_observe_repeat_loop_executes_tools_and_terminates(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Turn 1 writes calc.py + runs the (failing) test, turn 2 fixes
    calc.py + re-runs, turn 3 returns no tool calls (done). Assert: both
    files exist with the turn-2 content, the loop ran 3 transport turns,
    and it terminated on the no-tool-calls turn (not the cap)."""
    turns = [
        (
            _assistant(
                "writing first attempt",
                [
                    _tool_call(
                        "write_file",
                        {"path": "calc.py", "content": "def add(a, b):\n    return a - b\n"},
                    ),
                    _tool_call("run_bash", {"cmd": "echo turn1"}),
                ],
            ),
            40,
            20,
        ),
        (
            _assistant(
                "fixing the bug",
                [
                    _tool_call(
                        "write_file",
                        {"path": "calc.py", "content": "def add(a, b):\n    return a + b\n"},
                    ),
                    _tool_call("run_bash", {"cmd": "echo turn2"}),
                ],
            ),
            30,
            15,
        ),
        (_assistant("all done, test passes"), 5, 5),
    ]
    transport = _ScriptedTransport(turns)
    _install_transport(monkeypatch, transport)

    adapter = OllamaAgenticAdapter()
    assignment = RoleAssignment(provider="ollama_agentic", model_id="qwen2.5:7b-instruct-q4_K_M")

    result = adapter.invoke(
        "coder",
        "Build a calculator add() and test it.",
        assignment=assignment,
        cwd=tmp_path,
        timeout_s=30,
    )

    # The loop ran exactly 3 transport turns and stopped on the terminal one.
    assert len(transport.calls) == 3
    # Tools executed: the final write won, so calc.py has the FIX content.
    calc = tmp_path / "calc.py"
    assert calc.exists()
    assert calc.read_text(encoding="utf-8") == "def add(a, b):\n    return a + b\n"
    # Transcript records the edit -> observe -> repeat path.
    assert "TOOL CALL: write_file" in result.stdout
    assert "TOOL CALL: run_bash" in result.stdout
    assert "no tool calls" in result.stdout
    # Completed loop -> exit 0, not killed.
    assert result.exit_code == 0
    assert result.killed is False
    # Tokens summed across turns (40+30+5=75 in, 20+15+5=40 out).
    assert result.token_usage is not None
    assert result.token_usage["input_tokens"] == 75
    assert result.token_usage["output_tokens"] == 40


def test_model_can_observe_a_real_tool_result_between_turns(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The adapter feeds each tool result back as a ``role: tool`` message
    so turn N+1's transport call sees turn N's results. Assert the second
    transport call's messages include the tool result from turn 1."""
    turns = [
        (
            _assistant("step 1", [_tool_call("run_bash", {"cmd": "echo hello-from-turn-1"})]),
            10,
            5,
        ),
        (_assistant("done"), 2, 1),
    ]
    transport = _ScriptedTransport(turns)
    _install_transport(monkeypatch, transport)

    adapter = OllamaAgenticAdapter()
    assignment = RoleAssignment(provider="ollama_agentic", model_id="m")
    adapter.invoke("coder", "p", assignment=assignment, cwd=tmp_path, timeout_s=10)

    # The 2nd transport call's message list must contain a role:tool entry
    # carrying turn 1's bash output (so the model could observe it).
    second_call_messages = transport.calls[1]["messages"]
    tool_msgs = [m for m in second_call_messages if m.get("role") == "tool"]
    assert tool_msgs, "the tool result was not fed back to the model"
    assert any("hello-from-turn-1" in str(m.get("content", "")) for m in tool_msgs)


# ---------------------------------------------------------------------------
# 3. write_file path-confinement
# ---------------------------------------------------------------------------


def test_write_file_refuses_parent_escape(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A ``../`` escape is refused; the file must NOT land outside cwd."""
    cwd = tmp_path / "clone"
    cwd.mkdir()
    turns = [
        (
            _assistant(
                "escaping",
                [_tool_call("write_file", {"path": "../evil.py", "content": "pwned"})],
            ),
            1,
            1,
        ),
        (_assistant("done"), 0, 0),
    ]
    _install_transport(monkeypatch, _ScriptedTransport(turns))

    adapter = OllamaAgenticAdapter()
    assignment = RoleAssignment(provider="ollama_agentic", model_id="m")
    result = adapter.invoke("coder", "p", assignment=assignment, cwd=cwd, timeout_s=10)

    assert not (tmp_path / "evil.py").exists()
    assert "refused to write outside working directory" in result.stdout


def test_write_file_refuses_absolute_path_outside_cwd(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An absolute path pointing outside cwd is refused."""
    cwd = tmp_path / "clone"
    cwd.mkdir()
    outside = tmp_path / "outside.py"
    turns = [
        (
            _assistant(
                "escaping",
                [_tool_call("write_file", {"path": str(outside), "content": "x"})],
            ),
            1,
            1,
        ),
        (_assistant("done"), 0, 0),
    ]
    _install_transport(monkeypatch, _ScriptedTransport(turns))

    adapter = OllamaAgenticAdapter()
    assignment = RoleAssignment(provider="ollama_agentic", model_id="m")
    result = adapter.invoke("coder", "p", assignment=assignment, cwd=cwd, timeout_s=10)

    assert not outside.exists()
    assert "refused to write outside working directory" in result.stdout


def test_write_file_allows_nested_subdir_inside_cwd(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A nested relative path inside cwd is allowed (parent dirs created)."""
    turns = [
        (
            _assistant(
                "nested",
                [_tool_call("write_file", {"path": "src/pkg/mod.py", "content": "X = 1\n"})],
            ),
            1,
            1,
        ),
        (_assistant("done"), 0, 0),
    ]
    _install_transport(monkeypatch, _ScriptedTransport(turns))

    adapter = OllamaAgenticAdapter()
    assignment = RoleAssignment(provider="ollama_agentic", model_id="m")
    adapter.invoke("coder", "p", assignment=assignment, cwd=tmp_path, timeout_s=10)

    nested = tmp_path / "src" / "pkg" / "mod.py"
    assert nested.exists()
    assert nested.read_text(encoding="utf-8") == "X = 1\n"


# ---------------------------------------------------------------------------
# 4. run_bash runs in cwd
# ---------------------------------------------------------------------------


def test_run_bash_executes_in_cwd(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """run_bash runs the model's command IN cwd: a file the command
    writes lands under cwd, and its output is echoed to the transcript."""
    turns = [
        (
            _assistant(
                "running",
                [_tool_call("run_bash", {"cmd": "echo marker > made_here.txt && echo ranok"})],
            ),
            1,
            1,
        ),
        (_assistant("done"), 0, 0),
    ]
    _install_transport(monkeypatch, _ScriptedTransport(turns))

    adapter = OllamaAgenticAdapter()
    assignment = RoleAssignment(provider="ollama_agentic", model_id="m")
    result = adapter.invoke("coder", "p", assignment=assignment, cwd=tmp_path, timeout_s=30)

    # The command's side-effect file landed under cwd.
    assert (tmp_path / "made_here.txt").exists()
    # The tool result (exit_code + stdout) is echoed to the transcript.
    assert "exit_code=0" in result.stdout
    assert "ranok" in result.stdout


def test_run_bash_empty_cmd_returns_error(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    turns = [
        (_assistant("oops", [_tool_call("run_bash", {"cmd": ""})]), 1, 1),
        (_assistant("done"), 0, 0),
    ]
    _install_transport(monkeypatch, _ScriptedTransport(turns))
    adapter = OllamaAgenticAdapter()
    assignment = RoleAssignment(provider="ollama_agentic", model_id="m")
    result = adapter.invoke("coder", "p", assignment=assignment, cwd=tmp_path, timeout_s=10)
    assert "run_bash called with empty cmd" in result.stdout


def test_run_bash_timeout_returns_contract_string(tmp_path: Path) -> None:
    """A command that exceeds ``timeout_s`` returns the fixed
    ``"ERROR: command timed out after {timeout_s}s"`` tool-result string
    (the contract is unchanged by the FIX-2 process-tree kill rewrite)."""
    # A cross-platform sleep that outlasts the 1s timeout. ``python -c``
    # is on PATH in both the WSL substrate and the Windows dev box.
    cmd = f'"{sys.executable}" -c "import time; time.sleep(30)"'
    result = ollama_agentic._tool_run_bash(tmp_path, {"cmd": cmd}, timeout_s=1)
    assert result == "ERROR: command timed out after 1s"


@pytest.mark.skipif(
    not (hasattr(os, "killpg") and os.name == "posix"),
    reason="process-group kill is the POSIX (WSL2 substrate) path; Windows uses proc.kill()",
)
def test_run_bash_timeout_kills_grandchild_process_tree(tmp_path: Path) -> None:
    """On POSIX, a run_bash timeout must reap the WHOLE process tree, not
    just the direct shell child.

    The model's shell string backgrounds a long-lived grandchild that
    writes its PID to a file, then the shell itself sleeps past the
    timeout. After the timeout fires, the grandchild PID must be dead --
    proving ``start_new_session=True`` + ``os.killpg`` took out the orphan
    that a plain ``proc.kill()`` would have left running."""
    pidfile = tmp_path / "grandchild.pid"
    # Background a python sleeper that records its PID, then the shell
    # blocks on `wait` so the whole group is alive when the timeout hits.
    cmd = (
        f'"{sys.executable}" -c '
        f"\"import os,time;open(r'{pidfile}','w').write(str(os.getpid()));time.sleep(60)\" & "
        "wait"
    )
    result = ollama_agentic._tool_run_bash(tmp_path, {"cmd": cmd}, timeout_s=2)
    assert result == "ERROR: command timed out after 2s"

    # Give the SIGKILL a beat to land, then assert the grandchild is gone.
    assert pidfile.exists(), "grandchild never recorded its PID"
    gc_pid = int(pidfile.read_text().strip())
    deadline = time.monotonic() + 5.0
    alive = True
    while time.monotonic() < deadline:
        try:
            os.kill(gc_pid, 0)  # signal 0 = liveness probe, doesn't kill
        except ProcessLookupError:
            alive = False
            break
        except PermissionError:
            # Exists but not ours -- treat as alive (shouldn't happen here).
            alive = True
            break
        time.sleep(0.1)
    assert not alive, f"grandchild {gc_pid} survived the run_bash timeout (orphaned)"


# ---------------------------------------------------------------------------
# 5. Termination: no-tool-calls AND max_iters cap
# ---------------------------------------------------------------------------


def test_terminates_on_no_tool_calls(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A first turn with no tool_calls terminates immediately (1 turn)."""
    transport = _ScriptedTransport([(_assistant("nothing to do"), 3, 3)])
    _install_transport(monkeypatch, transport)
    adapter = OllamaAgenticAdapter()
    assignment = RoleAssignment(provider="ollama_agentic", model_id="m")
    result = adapter.invoke("coder", "p", assignment=assignment, cwd=tmp_path, timeout_s=10)
    assert len(transport.calls) == 1
    assert "no tool calls" in result.stdout
    assert result.exit_code == 0


def test_terminates_on_max_iters_cap(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A model that NEVER stops calling tools is bounded by max_iters.

    Script every turn to emit a tool call; with max_iters=3 the loop must
    make exactly 3 transport calls then stop with a cap-reached marker."""
    looping_turn = (
        _assistant("again", [_tool_call("run_bash", {"cmd": "echo loop"})]),
        2,
        2,
    )
    transport = _ScriptedTransport([looping_turn] * 10)
    _install_transport(monkeypatch, transport)
    adapter = OllamaAgenticAdapter()
    assignment = RoleAssignment(provider="ollama_agentic", model_id="m", params={"max_iters": 3})
    result = adapter.invoke("coder", "p", assignment=assignment, cwd=tmp_path, timeout_s=10)
    assert len(transport.calls) == 3
    assert "max_iters=3 reached" in result.stdout
    # Loop ran to the cap (model never finished) but the adapter itself
    # completed normally -> exit 0 (the verdict is the gate's job).
    assert result.exit_code == 0


# ---------------------------------------------------------------------------
# 6. RoleResult shape + cost ledger pins usd_signal=0
# ---------------------------------------------------------------------------


def test_role_result_shape_and_token_source_prefix(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    transport = _ScriptedTransport([(_assistant("done"), 12, 8)])
    _install_transport(monkeypatch, transport)
    adapter = OllamaAgenticAdapter()
    assignment = RoleAssignment(provider="ollama_agentic", model_id="m")
    result = adapter.invoke("coder", "p", assignment=assignment, cwd=tmp_path, timeout_s=10)

    assert isinstance(result, RoleResult)
    assert isinstance(result.stdout, str)
    assert result.stderr == ""
    assert result.exit_code == 0
    assert result.killed is False
    assert isinstance(result.duration_s, float)
    assert result.token_usage is not None
    assert set(result.token_usage) == {
        "input_tokens",
        "output_tokens",
        "cache_read_tokens",
        "source",
    }
    assert result.token_usage["cache_read_tokens"] == 0
    # Load-bearing: the source prefix is what cost.py keys on to pin $0.
    src = result.token_usage["source"]
    assert isinstance(src, str)
    assert src.startswith("ollama")
    assert src == "ollama-agentic-token-count"


def test_token_source_unreported_when_no_tokens(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """When the transport reports zero tokens across all turns, the source
    tag is the ``-unreported`` variant (still ``ollama*`` -> $0)."""
    transport = _ScriptedTransport([(_assistant("done"), 0, 0)])
    _install_transport(monkeypatch, transport)
    adapter = OllamaAgenticAdapter()
    assignment = RoleAssignment(provider="ollama_agentic", model_id="m")
    result = adapter.invoke("coder", "p", assignment=assignment, cwd=tmp_path, timeout_s=10)
    assert result.token_usage is not None
    assert result.token_usage["source"] == "ollama-agentic-unreported"
    assert str(result.token_usage["source"]).startswith("ollama")


def test_cost_ledger_pins_usd_signal_zero_for_adapter_source(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """End-to-end: the adapter's token_usage, recorded by CostLedger,
    yields ``usd_signal == 0.0`` because the source starts with
    ``"ollama"`` (cost.py's is_local_model branch). This is the load-
    bearing reason for the source-prefix tagging."""
    transport = _ScriptedTransport([(_assistant("done"), 1000, 2000)])
    _install_transport(monkeypatch, transport)
    adapter = OllamaAgenticAdapter()
    assignment = RoleAssignment(provider="ollama_agentic", model_id="qwen2.5:7b")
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
        provider="ollama_agentic",
        model_id="qwen2.5:7b",
    )
    assert row["usd_signal"] == 0.0
    # Token counts still recorded for telemetry continuity.
    assert row["input_tokens"] == 1000
    assert row["output_tokens"] == 2000


# ---------------------------------------------------------------------------
# 7. claude_bin accepted-and-ignored
# ---------------------------------------------------------------------------


def test_invoke_accepts_and_ignores_claude_bin(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``claude_bin`` is Anthropic-specific; the adapter must accept the
    kwarg (Protocol tolerance) and not raise."""
    transport = _ScriptedTransport([(_assistant("done"), 1, 1)])
    _install_transport(monkeypatch, transport)
    adapter = OllamaAgenticAdapter()
    assignment = RoleAssignment(provider="ollama_agentic", model_id="m")
    # Must NOT raise.
    result = adapter.invoke(
        "coder",
        "p",
        assignment=assignment,
        cwd=tmp_path,
        timeout_s=10,
        claude_bin="/fake/claude",
    )
    assert result.exit_code == 0


# ---------------------------------------------------------------------------
# 8. Factory + Provider enum membership
# ---------------------------------------------------------------------------


def test_factory_returns_and_caches_adapter() -> None:
    from void_furnace.models import get_client
    from void_furnace.models.factory import _reset_cache_for_tests

    _reset_cache_for_tests()
    ra = RoleAssignment(provider="ollama_agentic", model_id="qwen2.5:7b-instruct-q4_K_M")
    client = get_client(ra)
    assert isinstance(client, OllamaAgenticAdapter)
    assert client.provider == "ollama_agentic"
    # Same-provider re-dispatch (different model_id) returns the cached adapter.
    again = get_client(RoleAssignment(provider="ollama_agentic", model_id="mistral:7b"))
    assert again is client


def test_provider_enum_and_known_providers_include_ollama_agentic() -> None:
    assert Provider.OLLAMA_AGENTIC.value == "ollama_agentic"
    assert "ollama_agentic" in KNOWN_PROVIDERS
    # Membership check used by config validation picks it up.
    assert "ollama_agentic" in Provider
    # Phase OMR Step 3: the llamacpp provider was added alongside; assert
    # it is in the same provider set so a future enum re-shuffle that
    # drops it fails here too.
    assert Provider.LLAMACPP.value == "llamacpp"
    assert "llamacpp" in KNOWN_PROVIDERS
    assert "llamacpp" in Provider
    # Phase OMR Step 4: the llamacpp_agentic provider (the open coder).
    assert Provider.LLAMACPP_AGENTIC.value == "llamacpp_agentic"
    assert "llamacpp_agentic" in KNOWN_PROVIDERS
    assert "llamacpp_agentic" in Provider


# ---------------------------------------------------------------------------
# 9. Malformed tool-args tolerated
# ---------------------------------------------------------------------------


def test_tool_args_json_string_form_tolerated(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Some model/server combos return ``arguments`` as a JSON STRING
    rather than a dict; the adapter must parse it."""
    turns = [
        (
            _assistant(
                "json-string args",
                [_tool_call("write_file", '{"path": "j.py", "content": "J = 1\\n"}')],
            ),
            1,
            1,
        ),
        (_assistant("done"), 0, 0),
    ]
    _install_transport(monkeypatch, _ScriptedTransport(turns))
    adapter = OllamaAgenticAdapter()
    assignment = RoleAssignment(provider="ollama_agentic", model_id="m")
    adapter.invoke("coder", "p", assignment=assignment, cwd=tmp_path, timeout_s=10)
    j = tmp_path / "j.py"
    assert j.exists()
    assert j.read_text(encoding="utf-8") == "J = 1\n"


def test_tool_args_garbage_form_does_not_crash(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Unparseable / non-dict args coerce to an empty dict; write_file then
    surfaces a clear 'empty path' error rather than crashing the loop."""
    turns = [
        (
            _assistant(
                "garbage args",
                [
                    _tool_call("write_file", "this is not json"),
                    _tool_call("write_file", 12345),
                    _tool_call("write_file", None),
                ],
            ),
            1,
            1,
        ),
        (_assistant("done"), 0, 0),
    ]
    _install_transport(monkeypatch, _ScriptedTransport(turns))
    adapter = OllamaAgenticAdapter()
    assignment = RoleAssignment(provider="ollama_agentic", model_id="m")
    result = adapter.invoke("coder", "p", assignment=assignment, cwd=tmp_path, timeout_s=10)
    # Loop survived all three malformed calls and reached the terminal turn.
    assert result.exit_code == 0
    assert "write_file called with empty path" in result.stdout


def test_unknown_tool_name_tolerated(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """An unknown tool name yields an error result, not a crash."""
    turns = [
        (_assistant("bad tool", [_tool_call("delete_everything", {})]), 1, 1),
        (_assistant("done"), 0, 0),
    ]
    _install_transport(monkeypatch, _ScriptedTransport(turns))
    adapter = OllamaAgenticAdapter()
    assignment = RoleAssignment(provider="ollama_agentic", model_id="m")
    result = adapter.invoke("coder", "p", assignment=assignment, cwd=tmp_path, timeout_s=10)
    assert "unknown tool" in result.stdout


# ---------------------------------------------------------------------------
# 10. Transport failure
# ---------------------------------------------------------------------------


def test_transport_failure_yields_nonzero_exit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A transport error (e.g. connection refused) on the first turn
    surfaces as exit_code != 0 with the error in stderr -- the loop does
    not crash the factory tick."""

    def boom(*_args: Any, **_kwargs: Any) -> tuple[dict[str, Any], int, int]:
        import urllib.error

        raise urllib.error.URLError("connection refused")

    _install_transport(monkeypatch, boom)
    adapter = OllamaAgenticAdapter()
    assignment = RoleAssignment(provider="ollama_agentic", model_id="m")
    result = adapter.invoke("coder", "p", assignment=assignment, cwd=tmp_path, timeout_s=10)
    assert result.exit_code == 1
    assert "transport failed" in result.stderr
    assert "URLError" in result.stderr
    assert result.killed is False


# ---------------------------------------------------------------------------
# 11. run_dir threaded through
# ---------------------------------------------------------------------------


def test_run_dir_persists_transcript_and_exit_code(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """When a RunDir is supplied, the loop transcript lands in
    ``transcripts/<role>.log`` and the exit code in ``exit_codes.json``."""
    from void_furnace import run_dir as run_dir_mod

    transport = _ScriptedTransport(
        [
            (
                _assistant("w", [_tool_call("write_file", {"path": "a.py", "content": "A=1\n"})]),
                4,
                2,
            ),
            (_assistant("done"), 1, 1),
        ]
    )
    _install_transport(monkeypatch, transport)

    runs_dir = tmp_path / "runs"
    rd: RunDir = run_dir_mod.init(runs_dir, "run-xyz", issue_number=7, role="coder")

    adapter = OllamaAgenticAdapter()
    assignment = RoleAssignment(provider="ollama_agentic", model_id="m")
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
    assert "TOOL CALL: write_file" in transcript.read_text(encoding="utf-8")
    import json as _json

    exit_codes = _json.loads(rd.exit_codes_path.read_text(encoding="utf-8"))
    assert exit_codes["coder"] == 0


# ---------------------------------------------------------------------------
# 12. params resolution: max_iters / temperature / host / endpoint
# ---------------------------------------------------------------------------


def test_params_host_and_temperature_threaded_to_transport(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    transport = _ScriptedTransport([(_assistant("done"), 1, 1)])
    _install_transport(monkeypatch, transport)
    adapter = OllamaAgenticAdapter()
    assignment = RoleAssignment(
        provider="ollama_agentic",
        model_id="m",
        params={"host": "http://gpu-box:11434", "temperature": 0.7},
    )
    adapter.invoke("coder", "p", assignment=assignment, cwd=tmp_path, timeout_s=10)
    call = transport.calls[0]
    assert call["endpoint"] == "http://gpu-box:11434/api/chat"
    assert call["options"]["temperature"] == 0.7
    assert call["model"] == "m"


def test_params_endpoint_overrides_host(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    transport = _ScriptedTransport([(_assistant("done"), 1, 1)])
    _install_transport(monkeypatch, transport)
    adapter = OllamaAgenticAdapter()
    assignment = RoleAssignment(
        provider="ollama_agentic",
        model_id="m",
        params={
            "host": "http://ignored:11434",
            "endpoint": "http://explicit:9999/v1/chat",
        },
    )
    adapter.invoke("coder", "p", assignment=assignment, cwd=tmp_path, timeout_s=10)
    assert transport.calls[0]["endpoint"] == "http://explicit:9999/v1/chat"


def test_default_host_and_temperature_used_when_params_absent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    transport = _ScriptedTransport([(_assistant("done"), 1, 1)])
    _install_transport(monkeypatch, transport)
    adapter = OllamaAgenticAdapter()
    assignment = RoleAssignment(provider="ollama_agentic", model_id="m")
    adapter.invoke("coder", "p", assignment=assignment, cwd=tmp_path, timeout_s=10)
    call = transport.calls[0]
    assert call["endpoint"] == "http://127.0.0.1:11434/api/chat"
    assert call["options"]["temperature"] == 0.0


def test_malformed_max_iters_param_falls_back_to_default(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A non-positive / non-int max_iters falls back to the default cap of
    8 (so a TOML typo can't disable the termination guard or set it to a
    nonsense value)."""
    looping_turn = (_assistant("again", [_tool_call("run_bash", {"cmd": "echo x"})]), 1, 1)
    transport = _ScriptedTransport([looping_turn] * 20)
    _install_transport(monkeypatch, transport)
    adapter = OllamaAgenticAdapter()
    assignment = RoleAssignment(provider="ollama_agentic", model_id="m", params={"max_iters": -5})
    adapter.invoke("coder", "p", assignment=assignment, cwd=tmp_path, timeout_s=10)
    # Fell back to default cap of 8.
    assert len(transport.calls) == 8


def test_params_num_ctx_and_num_predict_forwarded_to_options(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """num_ctx from params and num_predict from max_tokens appear in the
    options dict sent to the transport when both are set in params."""
    transport = _ScriptedTransport([(_assistant("done"), 1, 1)])
    _install_transport(monkeypatch, transport)
    adapter = OllamaAgenticAdapter()
    assignment = RoleAssignment(
        provider="ollama_agentic",
        model_id="qwen2.5-coder:7b",
        params={"num_ctx": 8192, "max_tokens": 8192, "temperature": 0.0},
    )
    adapter.invoke("coder", "p", assignment=assignment, cwd=tmp_path, timeout_s=10)
    opts = transport.calls[0]["options"]
    assert opts["num_ctx"] == 8192
    assert opts["num_predict"] == 8192
    assert opts["temperature"] == 0.0


def test_params_num_ctx_absent_when_not_set(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """When num_ctx / max_tokens are absent from params, the options dict
    contains only temperature (unchanged behavior — no KeyError)."""
    transport = _ScriptedTransport([(_assistant("done"), 1, 1)])
    _install_transport(monkeypatch, transport)
    adapter = OllamaAgenticAdapter()
    assignment = RoleAssignment(provider="ollama_agentic", model_id="m")
    adapter.invoke("coder", "p", assignment=assignment, cwd=tmp_path, timeout_s=10)
    opts = transport.calls[0]["options"]
    assert "num_ctx" not in opts
    assert "num_predict" not in opts
    assert opts["temperature"] == 0.0


# ---------------------------------------------------------------------------
# 13. Production transport _http_chat_transport (FIX 3 -- the real seam)
# ---------------------------------------------------------------------------
#
# Every test above swaps the whole transport out, so the real Ollama
# JSON -> tuple parse is never exercised. These tests monkeypatch
# ``urllib.request.urlopen`` to return a canned ``/api/chat`` response so
# the production transport's parse path runs with NO live network.


class _FakeHTTPResponse:
    """Minimal context-manager standing in for ``urlopen``'s return.

    ``urllib.request.urlopen(...)`` is used as ``with urlopen(...) as resp:``
    and the adapter calls ``resp.read()``. This mimics exactly that surface.
    """

    def __init__(self, body: bytes) -> None:
        self._body = body

    def __enter__(self) -> _FakeHTTPResponse:
        return self

    def __exit__(self, *_exc: object) -> None:
        return None

    def read(self) -> bytes:
        return self._body


def _patch_urlopen(monkeypatch: pytest.MonkeyPatch, body: bytes) -> None:
    import urllib.request

    def fake_urlopen(_req: Any, timeout: int | None = None) -> _FakeHTTPResponse:  # noqa: ARG001
        return _FakeHTTPResponse(body)

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)


def test_http_transport_parses_message_and_token_counts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The real transport parses Ollama's ``/api/chat`` JSON into
    ``(message_dict, input_tokens, output_tokens)``."""
    import json as _json

    # A realistic Ollama /api/chat response: a message with tool_calls
    # plus the prompt_eval_count / eval_count token footer.
    body = _json.dumps(
        {
            "model": "qwen2.5:7b",
            "message": {
                "role": "assistant",
                "content": "writing the file",
                "tool_calls": [
                    {
                        "function": {
                            "name": "write_file",
                            "arguments": {"path": "calc.py", "content": "X = 1\n"},
                        }
                    }
                ],
            },
            "done": True,
            "prompt_eval_count": 123,
            "eval_count": 45,
        }
    ).encode("utf-8")
    _patch_urlopen(monkeypatch, body)

    msg, inp, out = ollama_agentic._http_chat_transport(
        "http://127.0.0.1:11434/api/chat",
        "qwen2.5:7b",
        [{"role": "user", "content": "build it"}],
        ollama_agentic._TOOLS,
        {"temperature": 0.0},
        30,
    )
    assert msg["content"] == "writing the file"
    assert msg["tool_calls"][0]["function"]["name"] == "write_file"
    assert inp == 123
    assert out == 45


def test_http_transport_non_dict_message_yields_empty_dict(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A ``message`` that isn't a dict (e.g. null) -> ``{}`` (guard)."""
    import json as _json

    body = _json.dumps({"message": None, "prompt_eval_count": 7, "eval_count": 3}).encode("utf-8")
    _patch_urlopen(monkeypatch, body)
    msg, inp, out = ollama_agentic._http_chat_transport(
        "http://127.0.0.1:11434/api/chat", "m", [], [], {"temperature": 0.0}, 10
    )
    assert msg == {}
    assert inp == 7
    assert out == 3


def test_http_transport_bool_token_counts_coerce_to_zero(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A JSON ``true`` in a token field must NOT count as 1 token.

    ``bool`` is a subclass of ``int`` in Python; the transport rejects
    bools explicitly so a stray ``true``/``false`` doesn't silently
    become 1/0 in the cost ledger."""
    import json as _json

    body = _json.dumps(
        {
            "message": {"role": "assistant", "content": "x"},
            "prompt_eval_count": True,
            "eval_count": False,
        }
    ).encode("utf-8")
    _patch_urlopen(monkeypatch, body)
    _msg, inp, out = ollama_agentic._http_chat_transport(
        "http://127.0.0.1:11434/api/chat", "m", [], [], {"temperature": 0.0}, 10
    )
    assert inp == 0
    assert out == 0


def test_http_transport_non_dict_response_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    """A non-object top-level JSON response raises RuntimeError (the loop
    catches it and surfaces a non-zero exit)."""
    import json as _json

    body = _json.dumps([1, 2, 3]).encode("utf-8")  # a JSON array, not an object
    _patch_urlopen(monkeypatch, body)
    with pytest.raises(RuntimeError):
        ollama_agentic._http_chat_transport(
            "http://127.0.0.1:11434/api/chat", "m", [], [], {"temperature": 0.0}, 10
        )


# ---------------------------------------------------------------------------
# 14. Tool-dispatch exceptions become tool-result strings (FIX 4)
# ---------------------------------------------------------------------------


def test_tool_oserror_becomes_tool_result_not_tick_crash(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An unexpected OSError inside a tool (e.g. PermissionError / disk
    full mid write_text) must be caught and returned as an
    ``"ERROR: <tool> failed: ..."`` tool-result string fed back to the
    model -- the loop continues and the error reaches the transcript,
    rather than propagating out of invoke() and crashing the tick."""

    def boom_write(*_a: Any, **_kw: Any) -> None:
        raise OSError("No space left on device")

    monkeypatch.setattr(Path, "write_text", boom_write)

    turns = [
        (
            _assistant(
                "writing",
                [_tool_call("write_file", {"path": "calc.py", "content": "X = 1\n"})],
            ),
            1,
            1,
        ),
        (_assistant("done"), 0, 0),
    ]
    transport = _ScriptedTransport(turns)
    _install_transport(monkeypatch, transport)

    adapter = OllamaAgenticAdapter()
    assignment = RoleAssignment(provider="ollama_agentic", model_id="m")
    # Must NOT raise -- the OSError is contained as a tool result.
    result = adapter.invoke("coder", "p", assignment=assignment, cwd=tmp_path, timeout_s=10)

    # The loop ran the SECOND (terminal) turn too -> it continued past the error.
    assert len(transport.calls) == 2
    # The error is in the transcript as a tool result.
    assert "write_file failed" in result.stdout
    assert "No space left on device" in result.stdout
    # And the error was fed BACK to the model (2nd turn's messages carry it).
    second_call_tool_msgs = [m for m in transport.calls[1]["messages"] if m.get("role") == "tool"]
    assert any("write_file failed" in str(m.get("content", "")) for m in second_call_tool_msgs)
    # Adapter itself completed normally.
    assert result.exit_code == 0


def test_dispatch_tool_does_not_swallow_keyboard_interrupt() -> None:
    """The catch-all is ``except Exception`` (NOT BaseException), so a
    KeyboardInterrupt / SystemExit from inside a tool still propagates --
    an operator Ctrl-C must abort, not be swallowed into a tool result.

    Phase OMR Step 4: ``_dispatch_tool`` + ``_tool_run_bash`` were lifted
    into :mod:`void_furnace.models._agentic_tools` (shared by both agentic
    adapters). ``_dispatch_tool`` resolves ``_tool_run_bash`` from that
    module's namespace, so the patch + call target ``_agentic_tools``
    (where the live definitions now are) rather than the ``ollama_agentic``
    re-export shim."""
    import pytest as _pytest

    from void_furnace.models import _agentic_tools

    def interrupt(*_a: Any, **_kw: Any) -> str:
        raise KeyboardInterrupt

    orig = _agentic_tools._tool_run_bash
    try:
        _agentic_tools._tool_run_bash = interrupt  # type: ignore[assignment]
        with _pytest.raises(KeyboardInterrupt):
            _agentic_tools._dispatch_tool(Path("."), "run_bash", {"cmd": "x"}, 10)
    finally:
        _agentic_tools._tool_run_bash = orig  # type: ignore[assignment]


# ---------------------------------------------------------------------------
# 15. Wire contract reaches the transport (FIX 5)
# ---------------------------------------------------------------------------


def test_first_transport_call_receives_tool_schemas_and_frame_order(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Lock the wire contract the model depends on: the FIRST transport
    call must carry both tool schemas (by name) and the messages must be
    [system frame, user prompt] in that order."""
    transport = _ScriptedTransport([(_assistant("done"), 1, 1)])
    _install_transport(monkeypatch, transport)
    adapter = OllamaAgenticAdapter()
    assignment = RoleAssignment(provider="ollama_agentic", model_id="m")
    adapter.invoke(
        "coder",
        "BUILD THE CALCULATOR",
        assignment=assignment,
        cwd=tmp_path,
        timeout_s=10,
    )

    first = transport.calls[0]
    # Both tool schemas advertised, addressable by function name.
    tool_names = {t["function"]["name"] for t in first["tools"]}
    assert tool_names == {"write_file", "run_bash"}
    # Frame order: messages[0] is the system frame, messages[1] is the user prompt.
    msgs = first["messages"]
    assert msgs[0]["role"] == "system"
    assert "coding agent" in msgs[0]["content"]
    assert msgs[1]["role"] == "user"
    assert msgs[1]["content"] == "BUILD THE CALCULATOR"


# ---------------------------------------------------------------------------
# 16. Lenient text-tool-call recovery (Step 15 -- Phase OSS soak Blocker B1)
# ---------------------------------------------------------------------------
#
# Small local models (qwen2.5-coder:7b) emit their tool call as a JSON blob
# in ``content`` with ZERO structured ``tool_calls``. The Step 13 zero-OAuth
# soak's ``coder.no_diff`` on 100% of attempts was this exact shape. The
# adapter now recovers those text-emitted calls so a diff actually lands.


def test_recovers_bare_text_tool_call_and_writes_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The soak's exact failure shape: turn 1 carries the write_file call as
    a JSON blob in ``content`` with NO structured tool_calls. The adapter
    must recover it, WRITE THE FILE (produce a diff), and continue."""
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

    adapter = OllamaAgenticAdapter()
    assignment = RoleAssignment(provider="ollama_agentic", model_id="qwen2.5-coder:7b")
    result = adapter.invoke(
        "coder", "Build the UI.", assignment=assignment, cwd=tmp_path, timeout_s=10
    )

    ui = tmp_path / "ui.py"
    assert ui.exists(), "recovery failed: no diff produced (the soak's coder.no_diff)"
    assert ui.read_text(encoding="utf-8") == 'import streamlit as st\nst.title("Calc")\n'
    assert "recovered 1 tool call(s) from message content" in result.stdout
    assert result.exit_code == 0


def test_recovered_text_call_is_fed_back_to_the_model(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """After recovering a text tool call, the assistant turn the adapter
    appends must carry the recovered ``tool_calls`` so the follow-up
    ``role:tool`` result links to a well-formed turn (mirrors the structured
    path)."""
    blob = '{"name": "write_file", "arguments": {"path": "a.py", "content": "A = 1\\n"}}'
    turns = [(_assistant(blob), 2, 2), (_assistant("done"), 0, 0)]
    transport = _ScriptedTransport(turns)
    _install_transport(monkeypatch, transport)
    adapter = OllamaAgenticAdapter()
    assignment = RoleAssignment(provider="ollama_agentic", model_id="m")
    adapter.invoke("coder", "p", assignment=assignment, cwd=tmp_path, timeout_s=10)

    # The 2nd transport call's history: the assistant turn carries the
    # recovered tool_calls, followed by a role:tool result.
    second = transport.calls[1]["messages"]
    assistant_turns = [m for m in second if m.get("role") == "assistant"]
    assert assistant_turns and assistant_turns[-1].get("tool_calls"), (
        "recovered tool_calls were not injected into the assistant turn"
    )
    tool_msgs = [m for m in second if m.get("role") == "tool"]
    assert any("wrote" in str(m.get("content", "")) for m in tool_msgs)


def test_recovers_wrapped_function_form_from_text(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The wrapped ``{"function": {"name":..., "arguments":...}}`` shape
    emitted as text (mirrors a structured tool_calls element) is recovered."""
    blob = (
        '{"function": {"name": "write_file", "arguments": {"path": "a.py", "content": "A = 1\\n"}}}'
    )
    turns = [(_assistant(blob), 1, 1), (_assistant("done"), 0, 0)]
    _install_transport(monkeypatch, _ScriptedTransport(turns))
    adapter = OllamaAgenticAdapter()
    assignment = RoleAssignment(provider="ollama_agentic", model_id="m")
    adapter.invoke("coder", "p", assignment=assignment, cwd=tmp_path, timeout_s=10)
    assert (tmp_path / "a.py").read_text(encoding="utf-8") == "A = 1\n"


def test_recovers_fenced_only_tool_call(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A tool call behind a LEADING markdown code fence (nothing before it)
    is recovered -- the fence is just formatting around an issued call."""
    blob = (
        '```json\n{"name": "write_file", "arguments": {"path": "b.py", "content": "B = 2\\n"}}\n```'
    )
    turns = [(_assistant(blob), 1, 1), (_assistant("done"), 0, 0)]
    _install_transport(monkeypatch, _ScriptedTransport(turns))
    adapter = OllamaAgenticAdapter()
    assignment = RoleAssignment(provider="ollama_agentic", model_id="m")
    adapter.invoke("coder", "p", assignment=assignment, cwd=tmp_path, timeout_s=10)
    assert (tmp_path / "b.py").read_text(encoding="utf-8") == "B = 2\n"


def test_does_not_execute_a_narrated_tool_call_in_prose(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A SUMMARY that narrates/quotes a call the model already made (prose
    first, JSON embedded) must NOT be re-executed -- re-running a narrated
    run_bash is non-idempotent/destructive. Recovery fires only when content
    BEGINS with the call, so this terminates with no side effect."""
    sentinel_name = "PWNED.txt"
    narrated = (
        'Done. I already ran {"name": "run_bash", "arguments": '
        '{"cmd": "echo pwned > ' + sentinel_name + '"}} successfully.'
    )
    transport = _ScriptedTransport([(_assistant(narrated), 3, 3)])
    _install_transport(monkeypatch, transport)
    adapter = OllamaAgenticAdapter()
    assignment = RoleAssignment(provider="ollama_agentic", model_id="m")
    result = adapter.invoke("coder", "p", assignment=assignment, cwd=tmp_path, timeout_s=10)
    # The narrated bash did NOT run; the loop terminated on the first turn.
    assert not (tmp_path / sentinel_name).exists()
    assert len(transport.calls) == 1
    assert "no tool calls" in result.stdout
    assert "recovered" not in result.stdout


def test_does_not_crash_on_deeply_nested_content(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Pathologically nested JSON-ish content must not raise out of the loop:
    ``raw_decode`` can throw ``RecursionError`` (not a ``JSONDecodeError``).
    The extractor swallows it to ``[]`` so the adapter keeps its no-crash
    contract (KDD-13)."""
    deep = "[" * 5000  # deep enough to exceed the recursion limit in raw_decode
    # Unit level: returns [] rather than raising.
    assert ollama_agentic._extract_tool_calls_from_content(deep) == []
    # Through the production caller: the loop terminates cleanly, exit 0.
    transport = _ScriptedTransport([(_assistant(deep), 1, 1)])
    _install_transport(monkeypatch, transport)
    adapter = OllamaAgenticAdapter()
    assignment = RoleAssignment(provider="ollama_agentic", model_id="m")
    result = adapter.invoke("coder", "p", assignment=assignment, cwd=tmp_path, timeout_s=10)
    assert result.exit_code == 0
    assert "no tool calls" in result.stdout


def test_structured_tool_calls_take_precedence_over_text(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """When the model DOES emit structured tool_calls, the text recovery must
    NOT fire (no double-execution, no override of the real calls)."""
    turns = [
        (
            _assistant(
                '{"name": "write_file", "arguments": {"path": "TEXT.py", "content": "x"}}',
                [_tool_call("write_file", {"path": "STRUCTURED.py", "content": "S = 1\n"})],
            ),
            1,
            1,
        ),
        (_assistant("done"), 0, 0),
    ]
    _install_transport(monkeypatch, _ScriptedTransport(turns))
    adapter = OllamaAgenticAdapter()
    assignment = RoleAssignment(provider="ollama_agentic", model_id="m")
    result = adapter.invoke("coder", "p", assignment=assignment, cwd=tmp_path, timeout_s=10)
    assert (tmp_path / "STRUCTURED.py").exists()
    assert not (tmp_path / "TEXT.py").exists()
    assert "recovered" not in result.stdout


def test_plain_text_summary_still_terminates_without_recovery(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A genuine plain-text 'done' summary recovers nothing -> the loop
    terminates exactly as before (no behavior change for well-behaved
    models / final summaries)."""
    transport = _ScriptedTransport([(_assistant("All done. The calculator works."), 3, 3)])
    _install_transport(monkeypatch, transport)
    adapter = OllamaAgenticAdapter()
    assignment = RoleAssignment(provider="ollama_agentic", model_id="m")
    result = adapter.invoke("coder", "p", assignment=assignment, cwd=tmp_path, timeout_s=10)
    assert len(transport.calls) == 1
    assert "no tool calls" in result.stdout
    assert "recovered" not in result.stdout


# --- direct unit tests of the extractor ------------------------------------


def test_extract_handles_file_content_full_of_braces() -> None:
    """A write_file whose ``content`` is full of braces/newlines (a dict
    literal) parses correctly -- raw_decode handles string literals, unlike
    a naive brace counter that would mis-split on the inner ``{``/``}``."""
    blob = json.dumps(
        {
            "name": "write_file",
            "arguments": {"path": "c.py", "content": "D = {'a': {'b': 1}}\nE = [1, 2]\n"},
        }
    )
    calls = ollama_agentic._extract_tool_calls_from_content(blob)
    assert len(calls) == 1
    assert calls[0]["function"]["name"] == "write_file"
    assert calls[0]["function"]["arguments"]["content"] == "D = {'a': {'b': 1}}\nE = [1, 2]\n"


def test_extract_recovers_python_triple_quoted_content() -> None:
    """A write_file whose ``content`` is a Python triple-quoted string is
    invalid JSON but a valid Python literal -- recovered via the
    ast.literal_eval fallback. This is the exact shape qwen2.5-coder:7b
    emitted that no_diff'd the Phase OSS v3 substrate soak 6+ times."""
    blob = (
        '{"name": "write_file", "arguments": {"path": "src/ops.py", '
        '"content": """from decimal import Decimal\n'
        'def add(a, b):\n    return Decimal(a) + Decimal(b)\n"""}}'
    )
    calls = ollama_agentic._extract_tool_calls_from_content(blob)
    assert len(calls) == 1
    assert calls[0]["function"]["name"] == "write_file"
    assert calls[0]["function"]["arguments"]["path"] == "src/ops.py"
    assert "from decimal import Decimal" in calls[0]["function"]["arguments"]["content"]


def test_extract_recovers_single_quoted_python_literal() -> None:
    """A single-quoted Python-literal tool call (also invalid JSON) recovers
    via the ast.literal_eval fallback."""
    blob = "{'name': 'run_bash', 'arguments': {'cmd': 'pytest -q'}}"
    calls = ollama_agentic._extract_tool_calls_from_content(blob)
    assert len(calls) == 1
    assert calls[0]["function"]["name"] == "run_bash"
    assert calls[0]["function"]["arguments"]["cmd"] == "pytest -q"


def test_extract_ignores_unknown_tool_names_and_prose() -> None:
    """JSON that doesn't name a known tool (or plain prose) recovers
    nothing -- so a summary embedding JSON isn't mis-executed."""
    extract = ollama_agentic._extract_tool_calls_from_content
    assert extract('{"name": "rm_rf", "arguments": {}}') == []
    assert extract("Looks good, all tests pass.") == []
    assert extract('{"unrelated": {"a": 1}}') == []
    assert extract("") == []
    # A KNOWN-tool call EMBEDDED in prose is not recovered (must BEGIN with it).
    assert extract('Done. I ran {"name": "run_bash", "arguments": {"cmd": "ls"}} ok.') == []


def test_extract_recovers_multiple_calls_from_a_json_list() -> None:
    """A JSON LIST of calls (some models batch) yields all known-tool calls
    in order."""
    blob = json.dumps(
        [
            {"name": "write_file", "arguments": {"path": "a.py", "content": "A"}},
            {"name": "run_bash", "arguments": {"cmd": "pytest"}},
            {"name": "not_a_tool", "arguments": {}},
        ]
    )
    calls = ollama_agentic._extract_tool_calls_from_content(blob)
    assert [c["function"]["name"] for c in calls] == ["write_file", "run_bash"]


def test_extract_tolerates_parameters_alias() -> None:
    """``parameters`` is accepted as an alias for ``arguments``."""
    calls = ollama_agentic._extract_tool_calls_from_content(
        '{"name": "run_bash", "parameters": {"cmd": "ls"}}'
    )
    assert calls == [{"function": {"name": "run_bash", "arguments": {"cmd": "ls"}}}]
