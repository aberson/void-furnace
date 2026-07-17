"""Tests for OllamaAdapter -- Phase M Step M3.

Coverage:

  1. Protocol satisfaction: OllamaAdapter is a structural
     ModelClient (isinstance + Protocol method shape).
  2. invoke() delegates to ``subprocess_runner.run_role_local`` via the
     module-level ``_default_runner`` test seam.
  3. Source-tag passthrough: the RoleResult returned by the underlying
     ``run_role_local`` (carrying ``source="ollama-token-count"`` or
     ``"ollama-unreported"``) is propagated unchanged so the cost
     ledger's ``is_local_model`` check at cost.py:91 keeps pinning
     ``usd_signal=0`` for local-model rows.
  4. ``assignment.params["model_bin"]`` honored when supplied; default
     ``"ollama"`` used otherwise.
  5. ``claude_bin`` kwarg accepted and silently ignored (Protocol
     tolerance for the Anthropic-specific knob).
  6. :class:`LocalModelUnavailable` propagates unchanged so the retro
     workflow can catch it and write ``retro_skipped.md``.
  7. ``run_dir`` is threaded into the underlying call (best-effort
     transcript persistence; the function writes prompt/transcript/
     exit-code files via the supplied :class:`RunDir`).
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from void_furnace.models import ModelClient, OllamaAdapter, RoleAssignment, ollama
from void_furnace.subprocess_runner import LocalModelUnavailable
from void_furnace.types import RoleResult


class _RecordingLocalRunner:
    """Module-shaped stub: exposes `run_role_local` like subprocess_runner."""

    def __init__(
        self,
        *,
        raise_unavailable: bool = False,
        source: str = "ollama-token-count",
    ) -> None:
        self.calls: list[dict[str, Any]] = []
        self._raise_unavailable = raise_unavailable
        self._source = source

    def run_role_local(
        self,
        role: str,
        prompt: str,
        *,
        model_bin: str = "ollama",
        model_name: str = "llama3.1:8b",
        cwd: Path | None = None,
        timeout_s: int = 60,
        run_dir: Any = None,
    ) -> RoleResult:
        self.calls.append(
            {
                "role": role,
                "prompt": prompt,
                "model_bin": model_bin,
                "model_name": model_name,
                "cwd": cwd,
                "timeout_s": timeout_s,
                "run_dir": run_dir,
            }
        )
        if self._raise_unavailable:
            raise LocalModelUnavailable(
                "local-model binary 'ollama' not found on PATH; install via runbook §Ollama setup"
            )
        return RoleResult(
            stdout="retro body",
            stderr="",
            exit_code=0,
            duration_s=0.4,
            token_usage={
                "input_tokens": 64,
                "output_tokens": 128,
                "cache_read_tokens": 0,
                "source": self._source,
            },
            killed=False,
        )


# ---------------------------------------------------------------------------
# 1. Protocol satisfaction
# ---------------------------------------------------------------------------


def test_ollama_adapter_satisfies_model_client_protocol() -> None:
    """OllamaAdapter is structurally a ModelClient (runtime-checkable
    Protocol). Mypy enforces the same shape at the factory's
    :func:`get_client` call site, but isinstance gives us a cheap
    runtime regression guard too."""
    adapter = OllamaAdapter()
    assert isinstance(adapter, ModelClient)
    assert adapter.provider == "ollama"


# ---------------------------------------------------------------------------
# 2 + 3. invoke() delegates + source-tag passthrough
# ---------------------------------------------------------------------------


def test_invoke_delegates_to_default_runner_and_passes_through_source_tag(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """invoke() must call _default_runner.run_role_local with the right
    args and return its RoleResult unchanged -- particularly the
    ``source`` tag, which cost.py:91 keys on to pin usd_signal=0 for
    any ``"ollama*"`` source.

    Test seam: monkeypatch the module attribute
    ``ollama._default_runner`` instead of passing a ``runner_module=``
    kwarg (the latter is not on the :class:`ModelClient` Protocol).
    """
    runner = _RecordingLocalRunner(source="ollama-token-count")
    monkeypatch.setattr(ollama, "_default_runner", runner)
    adapter = OllamaAdapter()
    assignment = RoleAssignment(provider="ollama", model_id="llama3.1:8b")

    result = adapter.invoke(
        "retro",
        "prompt body",
        assignment=assignment,
        cwd=tmp_path,
        timeout_s=120,
    )

    assert len(runner.calls) == 1
    call = runner.calls[0]
    assert call["role"] == "retro"
    assert call["prompt"] == "prompt body"
    assert call["model_bin"] == "ollama"
    assert call["model_name"] == "llama3.1:8b"
    assert call["cwd"] == tmp_path
    assert call["timeout_s"] == 120
    # RoleResult passes through unchanged -- the load-bearing source tag
    # survives the adapter's wrapping for cost.py's is_local_model check.
    assert result.stdout == "retro body"
    assert result.token_usage is not None
    assert result.token_usage["source"] == "ollama-token-count"


def test_invoke_passes_through_ollama_unreported_source_tag(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The second source-tag variant (no stderr stats footer) also
    propagates so cost.py's ``startswith("ollama")`` check fires for
    both."""
    runner = _RecordingLocalRunner(source="ollama-unreported")
    monkeypatch.setattr(ollama, "_default_runner", runner)
    adapter = OllamaAdapter()
    assignment = RoleAssignment(provider="ollama", model_id="llama3.1:8b")

    result = adapter.invoke(
        "retro",
        "p",
        assignment=assignment,
        cwd=tmp_path,
        timeout_s=10,
    )
    assert result.token_usage is not None
    assert result.token_usage["source"] == "ollama-unreported"


# ---------------------------------------------------------------------------
# 4. assignment.params["model_bin"] honored
# ---------------------------------------------------------------------------


def test_invoke_honors_model_bin_param_override(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``assignment.params["model_bin"]`` (str) overrides the default
    ``"ollama"`` binary name. Lets tests + operator setups point at a
    non-default install location without env-var plumbing."""
    runner = _RecordingLocalRunner()
    monkeypatch.setattr(ollama, "_default_runner", runner)
    adapter = OllamaAdapter()
    assignment = RoleAssignment(
        provider="ollama",
        model_id="llama3.1:8b",
        params={"model_bin": "/opt/ollama/bin/ollama"},
    )

    adapter.invoke(
        "retro",
        "p",
        assignment=assignment,
        cwd=tmp_path,
        timeout_s=10,
    )
    assert runner.calls[-1]["model_bin"] == "/opt/ollama/bin/ollama"


def test_invoke_ignores_non_string_model_bin_param(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A malformed ``model_bin`` (non-str) silently falls back to the
    ``"ollama"`` default instead of propagating a type confusion into
    the subprocess args list. Guards against a TOML int leaking through
    the params Mapping."""
    runner = _RecordingLocalRunner()
    monkeypatch.setattr(ollama, "_default_runner", runner)
    adapter = OllamaAdapter()
    assignment = RoleAssignment(
        provider="ollama",
        model_id="llama3.1:8b",
        params={"model_bin": 1234},  # type: ignore[dict-item]
    )

    adapter.invoke(
        "retro",
        "p",
        assignment=assignment,
        cwd=tmp_path,
        timeout_s=10,
    )
    assert runner.calls[-1]["model_bin"] == "ollama"


# ---------------------------------------------------------------------------
# 5. claude_bin accepted-and-ignored (Protocol tolerance)
# ---------------------------------------------------------------------------


def test_invoke_accepts_and_ignores_claude_bin_kwarg(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``claude_bin`` is Anthropic-CLI-specific. OllamaAdapter must
    accept the kwarg per the Protocol (so workflows can thread
    ``Config.claude_bin`` through without conditional dispatch) and
    silently ignore it (the value never reaches the run_role_local
    call -- the underlying function doesn't accept ``claude_bin``)."""
    runner = _RecordingLocalRunner()
    monkeypatch.setattr(ollama, "_default_runner", runner)
    adapter = OllamaAdapter()
    assignment = RoleAssignment(provider="ollama", model_id="llama3.1:8b")

    # Must NOT raise -- the Protocol requires accepting claude_bin.
    adapter.invoke(
        "retro",
        "p",
        assignment=assignment,
        cwd=tmp_path,
        timeout_s=10,
        claude_bin="/fake/claude",
    )
    # The claude_bin value never reached the underlying call (the
    # stub's signature has no claude_bin kwarg; the call dict's keys
    # confirm the kwarg was filtered upstream by the adapter).
    call = runner.calls[-1]
    assert "claude_bin" not in call


# ---------------------------------------------------------------------------
# 6. LocalModelUnavailable propagates unchanged
# ---------------------------------------------------------------------------


def test_invoke_propagates_local_model_unavailable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """When the underlying ``run_role_local`` raises
    :class:`LocalModelUnavailable` (Ollama binary missing or model not
    pulled), the adapter MUST propagate it unchanged so the retro
    workflow can catch it and write the ``retro_skipped.md`` fallback.

    Critical regression guard: wrapping the exception would silently
    convert "Ollama missing" into "Ollama failed" and the retro would
    take the FAILED path instead of SKIPPED_OLLAMA_UNAVAILABLE.
    """
    runner = _RecordingLocalRunner(raise_unavailable=True)
    monkeypatch.setattr(ollama, "_default_runner", runner)
    adapter = OllamaAdapter()
    assignment = RoleAssignment(provider="ollama", model_id="llama3.1:8b")

    with pytest.raises(LocalModelUnavailable, match="install via runbook"):
        adapter.invoke(
            "retro",
            "p",
            assignment=assignment,
            cwd=tmp_path,
            timeout_s=10,
        )


# ---------------------------------------------------------------------------
# 7. run_dir threaded through
# ---------------------------------------------------------------------------


def test_invoke_threads_run_dir_through_to_runner(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``run_dir`` (when supplied) MUST reach the underlying call so
    ``run_role_local`` can write prompt/transcript/exit-code artifacts
    into ``runs/<id>/``. Tests pass a sentinel object; production
    passes a :class:`RunDir`."""
    runner = _RecordingLocalRunner()
    monkeypatch.setattr(ollama, "_default_runner", runner)
    adapter = OllamaAdapter()
    assignment = RoleAssignment(provider="ollama", model_id="llama3.1:8b")

    sentinel: Any = object()
    adapter.invoke(
        "retro",
        "p",
        assignment=assignment,
        cwd=tmp_path,
        timeout_s=10,
        run_dir=sentinel,
    )
    assert runner.calls[-1]["run_dir"] is sentinel


def test_invoke_run_dir_defaults_to_none(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """When the caller omits ``run_dir``, the adapter must pass
    ``None`` (not a sentinel-missing object that would TypeError the
    underlying call) -- mirrors :func:`run_role_local`'s
    ``run_dir: RunDir | None = None`` default."""
    runner = _RecordingLocalRunner()
    monkeypatch.setattr(ollama, "_default_runner", runner)
    adapter = OllamaAdapter()
    assignment = RoleAssignment(provider="ollama", model_id="llama3.1:8b")

    adapter.invoke(
        "retro",
        "p",
        assignment=assignment,
        cwd=tmp_path,
        timeout_s=10,
    )
    assert runner.calls[-1]["run_dir"] is None
