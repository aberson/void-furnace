"""Tests for void_furnace.subprocess_runner.

The kill-chain test uses monkeypatch to simulate SIGTERM/SIGKILL refusal,
which is more portable across Linux/Windows than spawning a non-cooperative
child (Linux can't truly ignore SIGKILL; Windows has no SIGTERM concept).
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from void_furnace import subprocess_runner
from void_furnace.subprocess_runner import (
    LocalModelUnavailable,
    SubprocessUnkillable,
    _estimate_tokens,
    _parse_ollama_token_counts,
    _parse_usage,
    _strip_ansi,
    run_role,
    run_role_local,
)

# Fake-ollama fixture dir; see tests/fixtures/bin/{fake_ollama.py, ollama, ollama.bat}.
_FAKE_OLLAMA_DIR = Path(__file__).resolve().parent / "fixtures" / "bin"


def _inject_fake_ollama_on_path(monkeypatch: pytest.MonkeyPatch) -> None:
    """Prepend the fake-ollama fixture dir to PATH for the test.

    On Windows ``shutil.which("ollama")`` resolves via PATHEXT (default
    includes .BAT), so the ``ollama.bat`` shim wins. On POSIX the
    ``ollama`` shebang script is found directly.
    """
    assert _FAKE_OLLAMA_DIR.is_dir(), f"missing fake ollama fixtures at {_FAKE_OLLAMA_DIR}"
    new_path = str(_FAKE_OLLAMA_DIR) + os.pathsep + os.environ.get("PATH", "")
    monkeypatch.setenv("PATH", new_path)


def test_parse_usage_from_claude_json() -> None:
    """The JSON envelope shape verified against claude CLI 2.1.138."""
    sample = json.dumps(
        {
            "type": "result",
            "result": "hello",
            "usage": {
                "input_tokens": 12,
                "output_tokens": 5,
                "cache_read_input_tokens": 0,
                "cache_creation_input_tokens": 0,
            },
        }
    )
    parsed = _parse_usage(sample)
    assert parsed is not None
    assert parsed["input_tokens"] == 12
    assert parsed["output_tokens"] == 5
    assert parsed["cache_read_tokens"] == 0
    assert parsed["source"] == "claude_json"


def test_parse_usage_returns_none_on_garbage() -> None:
    assert _parse_usage("not json at all") is None
    assert _parse_usage("") is None
    assert _parse_usage('{"no": "usage"}') is None


def test_estimate_tokens_word_count_fallback() -> None:
    assert _estimate_tokens("") == 0
    # 10 words × 1.3 = 13
    assert _estimate_tokens("one two three four five six seven eight nine ten") == 13


def test_run_role_happy_path(tmp_path: Path) -> None:
    """Use a stub `claude` script that emits JSON and exits 0."""
    stub = tmp_path / "claude_stub.py"
    stub.write_text(
        "import json,sys\n"
        "sys.stdin.read()\n"
        "print(json.dumps({'usage': {'input_tokens': 7, 'output_tokens': 3}}))\n",
        encoding="utf-8",
    )
    # Run the stub with python; treat the python interpreter as `claude_bin`
    # and the stub path as the first extra arg.
    result = run_role(
        role="triage",
        prompt="hello",
        cwd=tmp_path,
        timeout_s=10,
        claude_bin=sys.executable,
        extra_args=[str(stub)],
        claude_args=[],
    )
    assert result.exit_code == 0
    assert result.killed is False
    assert result.token_usage is not None
    assert result.token_usage["source"] == "claude_json"
    assert result.token_usage["input_tokens"] == 7


def test_run_role_falls_back_to_estimator_when_no_json(tmp_path: Path) -> None:
    """If claude doesn't emit usage JSON, estimator fills in token counts."""
    stub = tmp_path / "claude_stub.py"
    stub.write_text(
        "import sys\nsys.stdin.read()\nprint('plain text response no json')\n",
        encoding="utf-8",
    )
    result = run_role(
        role="triage",
        prompt="hello world",
        cwd=tmp_path,
        timeout_s=10,
        claude_bin=sys.executable,
        extra_args=[str(stub)],
        claude_args=[],
    )
    assert result.exit_code == 0
    assert result.token_usage is not None
    assert result.token_usage["source"] == "estimated"
    assert int(result.token_usage["input_tokens"]) > 0


def test_run_role_timeout_triggers_kill_chain(tmp_path: Path) -> None:
    """A long-sleeping subprocess hits timeout, gets terminated, returns killed=True."""
    stub = tmp_path / "claude_stub.py"
    stub.write_text(
        "import sys, time\nsys.stdin.read()\ntime.sleep(30)\n",
        encoding="utf-8",
    )
    result = run_role(
        role="triage",
        prompt="hi",
        cwd=tmp_path,
        timeout_s=1,
        claude_bin=sys.executable,
        extra_args=[str(stub)],
        claude_args=[],
        sigterm_grace_s=2.0,
        sigkill_grace_s=2.0,
    )
    assert result.killed is True
    # token_usage falls back to estimator.
    assert result.token_usage is not None
    assert result.token_usage["source"] == "estimated"


def test_run_role_raises_subprocess_unkillable(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """When SIGTERM AND SIGKILL both fail to terminate, we raise."""
    stub = tmp_path / "claude_stub.py"
    stub.write_text(
        "print('done')\n",  # exit immediately, do NOT block on stdin
        encoding="utf-8",
    )

    real_popen = subprocess.Popen

    class StubbornPopen(real_popen):  # type: ignore[type-arg]
        """A Popen subclass whose communicate() always raises TimeoutExpired."""

        def communicate(  # type: ignore[override]
            self, input: object = None, timeout: float | None = None
        ) -> tuple[str, str]:
            raise subprocess.TimeoutExpired(cmd=self.args, timeout=timeout or 0)

        def terminate(self) -> None:
            return None

        def kill(self) -> None:
            return None

    monkeypatch.setattr(subprocess_runner.subprocess, "Popen", StubbornPopen)
    try:
        with pytest.raises(SubprocessUnkillable):
            run_role(
                role="triage",
                prompt="hello",
                cwd=tmp_path,
                timeout_s=1,
                claude_bin=sys.executable,
                extra_args=[str(stub)],
                claude_args=[],
                sigterm_grace_s=0.05,
                sigkill_grace_s=0.05,
            )
    finally:
        # Restore so any lingering Popen __del__ uses the real class.
        monkeypatch.setattr(subprocess_runner.subprocess, "Popen", real_popen)


def test_run_role_envelope_happy_path_surfaces_inner_result(tmp_path: Path) -> None:
    """When the stub emits a `claude --output-format json` envelope with
    `result`, `usage`, and `is_error=false`, `RoleResult.stdout` must
    equal the inner `.result` string (NOT the raw envelope) AND
    `token_usage` must come from the parsed `usage` block.

    This is the regression for the live-triage envelope bug: workflow
    parsers regex over `RoleResult.stdout`, so they need to see the
    model's actual response text, not a JSON quote.
    """
    inner = "VERDICT: ACCEPT\nREASON: derivable from MISSION"
    envelope = {
        "type": "result",
        "subtype": "success",
        "is_error": False,
        "duration_ms": 4120,
        "result": inner,
        "usage": {
            "input_tokens": 2,
            "cache_read_input_tokens": 12736,
            "output_tokens": 71,
        },
    }
    stub = tmp_path / "claude_stub.py"
    stub.write_text(
        f"import json,sys\nsys.stdin.read()\nprint(json.dumps({envelope!r}))\n",
        encoding="utf-8",
    )
    result = run_role(
        role="triage",
        prompt="hello",
        cwd=tmp_path,
        timeout_s=10,
        claude_bin=sys.executable,
        extra_args=[str(stub)],
        claude_args=[],
    )
    assert result.exit_code == 0
    assert result.killed is False
    # The inner `result` text -- workflow parsers see THIS string.
    assert result.stdout == inner
    # Token usage from the envelope, tagged claude_json.
    assert result.token_usage is not None
    assert result.token_usage["source"] == "claude_json"
    assert result.token_usage["input_tokens"] == 2
    assert result.token_usage["output_tokens"] == 71
    assert result.token_usage["cache_read_tokens"] == 12736


def test_run_role_envelope_is_error_falls_back_to_raw(tmp_path: Path) -> None:
    """When the envelope has `is_error=true`, the inner `result` field is
    an error message (NOT a model response). `RoleResult.stdout` must be
    the RAW envelope so workflows can detect the failure mode and route
    via reject-bias; `token_usage` falls back to the estimator (we never
    surface usage from an error envelope as `claude_json`).
    """
    envelope = {
        "type": "result",
        "is_error": True,
        "result": "rate limit exceeded",
        "usage": {"input_tokens": 0, "output_tokens": 0},
    }
    raw = json.dumps(envelope)
    stub = tmp_path / "claude_stub.py"
    stub.write_text(
        "import sys\nsys.stdin.read()\nprint(" + repr(raw) + ")\n",
        encoding="utf-8",
    )
    result = run_role(
        role="triage",
        prompt="hello",
        cwd=tmp_path,
        timeout_s=10,
        claude_bin=sys.executable,
        extra_args=[str(stub)],
        claude_args=[],
    )
    # Raw envelope (with trailing newline from print) preserved -- the
    # inner "rate limit exceeded" must NOT have been substituted.
    assert "rate limit exceeded" in result.stdout
    assert '"is_error": true' in result.stdout
    # Estimator fallback: source != "claude_json".
    assert result.token_usage is not None
    assert result.token_usage["source"] == "estimated"


def test_run_role_envelope_malformed_json_falls_back_to_raw(tmp_path: Path) -> None:
    """When stdout is plain text (NOT a JSON envelope), pass it through
    verbatim and use the estimator for token counts."""
    stub = tmp_path / "claude_stub.py"
    stub.write_text(
        "import sys\nsys.stdin.read()\nprint('not json at all -- plain reply')\n",
        encoding="utf-8",
    )
    result = run_role(
        role="triage",
        prompt="hello world",
        cwd=tmp_path,
        timeout_s=10,
        claude_bin=sys.executable,
        extra_args=[str(stub)],
        claude_args=[],
    )
    assert "not json at all" in result.stdout
    assert result.token_usage is not None
    assert result.token_usage["source"] == "estimated"


def test_run_role_envelope_missing_result_field_falls_back_to_raw(tmp_path: Path) -> None:
    """An envelope with `usage` but no `.result` field must still surface
    the raw envelope to callers (no inner text to substitute), AND the
    `usage` block should still be parsed for the cost ledger."""
    envelope = {
        "type": "result",
        "is_error": False,
        "usage": {"input_tokens": 5, "output_tokens": 11},
    }
    raw = json.dumps(envelope)
    stub = tmp_path / "claude_stub.py"
    stub.write_text(
        "import sys\nsys.stdin.read()\nprint(" + repr(raw) + ")\n",
        encoding="utf-8",
    )
    result = run_role(
        role="triage",
        prompt="hi",
        cwd=tmp_path,
        timeout_s=10,
        claude_bin=sys.executable,
        extra_args=[str(stub)],
        claude_args=[],
    )
    # Raw envelope preserved (no inner result to substitute).
    assert '"input_tokens": 5' in result.stdout
    # But the usage was still recovered from the envelope.
    assert result.token_usage is not None
    assert result.token_usage["source"] == "claude_json"
    assert result.token_usage["input_tokens"] == 5
    assert result.token_usage["output_tokens"] == 11


def test_run_role_writes_transcript_and_exit_code_to_run_dir(tmp_path: Path) -> None:
    """H1: when a RunDir is passed, run_role MUST persist
    transcripts/<role>.log and contribute to exit_codes.json."""
    from void_furnace import run_dir as run_dir_module

    handle = run_dir_module.init(tmp_path / "runs", "01H_RR", issue_number=1, role="triage")
    stub = tmp_path / "claude_stub.py"
    stub.write_text(
        "import json,sys\nsys.stdin.read()\n"
        "print(json.dumps({'usage':{'input_tokens':1,'output_tokens':1}}))\n",
        encoding="utf-8",
    )
    result = run_role(
        role="triage",
        prompt="hello",
        cwd=tmp_path,
        timeout_s=10,
        claude_bin=sys.executable,
        extra_args=[str(stub)],
        claude_args=[],
        run_dir=handle,
    )
    assert result.exit_code == 0
    assert (handle.path / "transcripts" / "triage.log").is_file()
    ec = json.loads((handle.path / "exit_codes.json").read_text(encoding="utf-8"))
    assert ec["triage"] == 0


def test_run_role_handles_run_dir_write_failure_gracefully(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Best-effort contract: an ``OSError`` from RunDir.write_transcript
    (or update_exit_codes) must NOT propagate out of ``run_role``. The
    role result still reaches the caller, and a structured WARNING is
    logged so the failure is observable in journalctl.
    """
    import logging as _logging

    from void_furnace import run_dir as run_dir_module

    handle = run_dir_module.init(tmp_path / "runs", "01H_RR_FAIL", issue_number=1, role="triage")
    stub = tmp_path / "claude_stub.py"
    stub.write_text(
        "import sys\nsys.stdin.read()\nprint('ok')\n",
        encoding="utf-8",
    )

    def _boom(self: object, role: str, stdout: str, stderr: str) -> None:
        raise OSError("simulated disk failure")

    monkeypatch.setattr(run_dir_module.RunDir, "write_transcript", _boom)

    with caplog.at_level(_logging.WARNING, logger="void_furnace.subprocess_runner"):
        result = run_role(
            role="triage",
            prompt="hello",
            cwd=tmp_path,
            timeout_s=10,
            claude_bin=sys.executable,
            extra_args=[str(stub)],
            claude_args=[],
            run_dir=handle,
        )

    # Role result still returned cleanly.
    assert result.exit_code == 0
    assert result.killed is False
    # Structured WARNING surfaced for observability.
    transcript_warns = [r for r in caplog.records if "transcript_write_failed" in r.message]
    assert transcript_warns, "expected WARNING log on RunDir write failure"


def test_run_role_envelope_shape_violation_falls_back_and_warns(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """H3 Invariant 1 (`subprocess_runner.envelope_shape_violation`):
    an envelope that decodes as a dict with `is_error=false` (or no
    is_error key) BUT is missing BOTH `result` and `usage` top-level
    keys is malformed. The runner must:

      - log `subprocess_runner.envelope_shape_violation` at WARNING
        (visible in journalctl as a structured event),
      - fall back to the raw stdout (so workflow regex parsers can
        route via reject-bias just like the existing is_error=true
        fallback path -- no NEW fallback branch added).
    """
    import logging as _logging

    # An envelope shaped like a result-type-tagged dict but missing the
    # two keys workflows actually depend on. is_error is False explicitly
    # so the existing error-path fallback does not fire and the new
    # shape check is what gates the fallback.
    envelope = {
        "type": "result",
        "is_error": False,
        "duration_ms": 5000,
        "subtype": "success",
    }
    raw = json.dumps(envelope)
    stub = tmp_path / "claude_stub.py"
    stub.write_text(
        "import sys\nsys.stdin.read()\nprint(" + repr(raw) + ")\n",
        encoding="utf-8",
    )

    with caplog.at_level(_logging.WARNING, logger="void_furnace.subprocess_runner"):
        result = run_role(
            role="triage",
            prompt="hello",
            cwd=tmp_path,
            timeout_s=10,
            claude_bin=sys.executable,
            extra_args=[str(stub)],
            claude_args=[],
        )

    # Fallback engaged: raw envelope preserved so workflow parsers see it.
    assert '"type": "result"' in result.stdout
    assert '"is_error": false' in result.stdout
    # Token usage falls back to estimator.
    assert result.token_usage is not None
    assert result.token_usage["source"] == "estimated"
    # Structured WARNING surfaced.
    shape_warns = [
        r for r in caplog.records if "subprocess_runner.envelope_shape_violation" in r.message
    ]
    assert shape_warns, "expected subprocess_runner.envelope_shape_violation WARNING in log"


def test_run_role_kdd13_uses_args_list_shell_false(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """KDD-13 enforcement: confirm Popen is called with args list and shell=False."""
    captured: dict[str, object] = {}
    real_popen = subprocess.Popen

    class CapturePopen(real_popen):  # type: ignore[type-arg]
        def __init__(self, args: object, **kwargs: object) -> None:
            captured["args"] = args
            captured["shell"] = kwargs.get("shell")
            super().__init__(args, **kwargs)  # type: ignore[arg-type]

    stub = tmp_path / "stub.py"
    stub.write_text("import sys\nsys.stdin.read()\nprint('ok')\n", encoding="utf-8")

    monkeypatch.setattr(subprocess_runner.subprocess, "Popen", CapturePopen)
    run_role(
        role="triage",
        prompt="x",
        cwd=tmp_path,
        timeout_s=10,
        claude_bin=sys.executable,
        extra_args=[str(stub)],
        claude_args=[],
    )
    assert isinstance(captured["args"], list)
    assert captured["shell"] is False


# ---------------------------------------------------------------------------
# R5: run_role_local + LocalModelUnavailable
# ---------------------------------------------------------------------------


def test_run_role_unchanged_behavior(tmp_path: Path) -> None:
    """R5 sanity check: the Claude-flavored ``run_role`` still works as
    before; no regression from the local-model additions in the same
    module.
    """
    stub = tmp_path / "claude_stub.py"
    stub.write_text(
        "import json,sys\n"
        "sys.stdin.read()\n"
        "print(json.dumps({'usage': {'input_tokens': 4, 'output_tokens': 2}}))\n",
        encoding="utf-8",
    )
    result = run_role(
        role="triage",
        prompt="ping",
        cwd=tmp_path,
        timeout_s=10,
        claude_bin=sys.executable,
        extra_args=[str(stub)],
        claude_args=[],
    )
    assert result.exit_code == 0
    assert result.killed is False
    assert result.token_usage is not None
    assert result.token_usage["source"] == "claude_json"


def test_parse_ollama_token_counts_happy_path() -> None:
    """When Ollama's stderr stats footer contains both numbers, we
    return them as ``(prompt_tokens, eval_tokens)``.
    """
    stderr = (
        "total duration:       1.2s\n"
        "load duration:        50ms\n"
        "prompt eval count:    27 token(s)\n"
        "prompt eval duration: 100ms\n"
        "eval count:           42 token(s)\n"
        "eval duration:        1.1s\n"
    )
    parsed = _parse_ollama_token_counts(stderr)
    assert parsed == (27, 42)


def test_parse_ollama_token_counts_returns_none_when_missing() -> None:
    """Empty / non-stats stderr returns None so the caller can fall
    back to ``ollama-unreported``."""
    assert _parse_ollama_token_counts("") is None
    assert _parse_ollama_token_counts("some unrelated message") is None
    # Only one of the two counts present is still unparseable.
    assert _parse_ollama_token_counts("prompt eval count: 5 token(s)\n") is None


def test_run_role_local_happy_path(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Fake ollama returns "model output text"; assert RoleResult is
    populated correctly with default source="ollama-unreported"."""
    _inject_fake_ollama_on_path(monkeypatch)
    monkeypatch.setenv("FAKE_OLLAMA_RUN_STDOUT", "model output text\n")

    result = run_role_local(
        role="retro",
        prompt="hi",
        cwd=tmp_path,
        timeout_s=10,
    )
    assert result.exit_code == 0
    assert result.killed is False
    assert "model output text" in result.stdout
    assert result.token_usage is not None
    # Default fake stderr is empty -> ollama-unreported.
    assert result.token_usage["source"] == "ollama-unreported"
    assert result.token_usage["input_tokens"] == 0
    assert result.token_usage["output_tokens"] == 0


def test_run_role_local_parses_stderr_token_counts(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """When fake ollama emits Ollama's stats footer on stderr, the
    parsed counts land on ``token_usage`` with source=ollama-token-count.
    """
    _inject_fake_ollama_on_path(monkeypatch)
    monkeypatch.setenv("FAKE_OLLAMA_RUN_STDOUT", "ok\n")
    monkeypatch.setenv(
        "FAKE_OLLAMA_RUN_STDERR",
        "prompt eval count:    11 token(s)\neval count: 22 token(s)\n",
    )

    result = run_role_local(role="retro", prompt="ping", cwd=tmp_path, timeout_s=10)
    assert result.exit_code == 0
    assert result.token_usage is not None
    assert result.token_usage["source"] == "ollama-token-count"
    assert result.token_usage["input_tokens"] == 11
    assert result.token_usage["output_tokens"] == 22


def test_run_role_local_missing_binary_raises_LocalModelUnavailable(
    tmp_path: Path,
) -> None:
    """When ``model_bin`` is not on PATH, ``LocalModelUnavailable`` is
    raised with the runbook hint in the message.
    """
    with pytest.raises(LocalModelUnavailable) as excinfo:
        run_role_local(
            role="retro",
            prompt="hi",
            model_bin="ollama-does-not-exist-xyz",
            cwd=tmp_path,
            timeout_s=5,
        )
    assert "runbook" in str(excinfo.value)


def test_run_role_local_model_missing_raises_LocalModelUnavailable(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """When ``ollama list`` returns nonzero (no model pulled), the
    runner raises ``LocalModelUnavailable``.
    """
    _inject_fake_ollama_on_path(monkeypatch)
    monkeypatch.setenv("FAKE_OLLAMA_LIST_RC", "1")

    with pytest.raises(LocalModelUnavailable) as excinfo:
        run_role_local(role="retro", prompt="hi", cwd=tmp_path, timeout_s=5)
    assert "runbook" in str(excinfo.value)


def test_run_role_local_timeout_marks_killed_true(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """When the fake ollama sleeps past timeout_s, RoleResult.killed is
    True and exit_code reflects the kill (-1).
    """
    _inject_fake_ollama_on_path(monkeypatch)
    # Sleep longer than timeout to force TimeoutExpired.
    monkeypatch.setenv("FAKE_OLLAMA_RUN_SLEEP_S", "5")

    result = run_role_local(role="retro", prompt="hi", cwd=tmp_path, timeout_s=1)
    assert result.killed is True
    assert result.exit_code == -1
    # Token usage falls back to ollama-unreported on the timeout path.
    assert result.token_usage is not None
    assert result.token_usage["source"] == "ollama-unreported"


def test_run_role_local_run_dir_persists_transcript(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """When a RunDir is passed, prompt+transcript+exit code land in
    runs/<id>/ per the standard layout (mirrors run_role's H1 contract).
    """
    from void_furnace import run_dir as run_dir_module

    _inject_fake_ollama_on_path(monkeypatch)
    monkeypatch.setenv("FAKE_OLLAMA_RUN_STDOUT", "retro draft text\n")
    monkeypatch.setenv("FAKE_OLLAMA_RUN_STDERR", "fake stats: ok\n")

    handle = run_dir_module.init(tmp_path / "runs", "01H_R5", issue_number=99, role="retro")
    result = run_role_local(
        role="retro",
        prompt="hello local model",
        cwd=tmp_path,
        timeout_s=10,
        run_dir=handle,
    )
    assert result.exit_code == 0
    transcript = handle.path / "transcripts" / "retro.log"
    assert transcript.is_file()
    body = transcript.read_text(encoding="utf-8")
    assert "retro draft text" in body
    assert "fake stats: ok" in body
    prompt_file = handle.path / "prompts" / "retro.txt"
    assert prompt_file.is_file()
    assert prompt_file.read_text(encoding="utf-8") == "hello local model"
    ec = json.loads((handle.path / "exit_codes.json").read_text(encoding="utf-8"))
    assert ec["retro"] == 0


def test_run_role_local_kdd13_uses_args_list_shell_false(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """KDD-13 enforcement on ``run_role_local``: subprocess.run must be
    called with an args list and shell=False, both for the availability
    probe and for the model invocation.
    """
    _inject_fake_ollama_on_path(monkeypatch)
    captured: list[dict[str, object]] = []
    real_run = subprocess_runner.subprocess.run

    def capture_run(args: object, **kwargs: object) -> object:
        captured.append({"args": args, "shell": kwargs.get("shell")})
        return real_run(args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(subprocess_runner.subprocess, "run", capture_run)
    run_role_local(role="retro", prompt="x", cwd=tmp_path, timeout_s=10)

    # At least two calls: availability probe (`ollama list`) + model run.
    assert len(captured) >= 2
    for call in captured:
        assert isinstance(call["args"], list)
        assert call["shell"] is False


# ---------------------------------------------------------------------------
# Phase OSS Step 11: ANSI strip on the local-model capture path
# ---------------------------------------------------------------------------


def test_strip_ansi_removes_escapes_and_preserves_text() -> None:
    """`_strip_ansi` removes CSI cursor/erase codes but keeps the text.

    Models the exact artifact ``ollama run`` leaks: cursor-back + erase-line
    pairs (``ESC[6D ESC[K``) interleaved into the response.
    """
    raw = "VERDICT: PASS\x1b[6D\x1b[K\nREASON: ok\x1b[2D\x1b[Kclean\x1b[Ktail"
    out = _strip_ansi(raw)
    assert "\x1b" not in out
    assert "VERDICT: PASS" in out
    assert "REASON: ok" in out
    # No-escape text is returned unchanged; empty stays empty.
    assert _strip_ansi("plain text\nline2") == "plain text\nline2"
    assert _strip_ansi("") == ""


def test_run_role_local_strips_ansi_from_stdout(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """run_role_local strips ANSI from captured stdout so downstream verdict
    parsers see a clean, line-anchored ``VERDICT:`` line.

    Regression guard for the Phase OSS Step 11 finding: an escape sequence
    interleaved with a VERDICT token would otherwise break a line-anchored
    ``^VERDICT:`` regex in production even though it didn't in the benchmark.
    """
    import re

    monkeypatch.setattr(subprocess_runner, "_check_ollama_available", lambda model_bin: "ollama")
    ansi_stdout = "VERDICT: PASS\x1b[6D\x1b[K\nREASON: gates green\x1b[2D\x1b[K\n"

    def fake_run(args: object, **kwargs: object) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(args, 0, stdout=ansi_stdout, stderr="")

    monkeypatch.setattr(subprocess_runner.subprocess, "run", fake_run)

    result = run_role_local(role="validator", prompt="hi", cwd=tmp_path, timeout_s=10)

    assert "\x1b" not in result.stdout, "RoleResult.stdout still carries ANSI escapes"
    # The verdict line is intact AND line-anchored-parseable after the strip.
    assert re.search(r"(?m)^VERDICT:\s*PASS\b", result.stdout), (
        "a line-anchored ^VERDICT: regex must match after ANSI stripping"
    )
