"""Unit tests for :mod:`void_furnace_ui._banner`.

Drives :func:`render_pause_banner` directly with a streamlit stub +
monkeypatched :func:`operator_actions.is_factory_paused` and
:meth:`OperatorOverridesLedger.latest_pause` /
:meth:`OperatorOverridesLedger.latest_resume`. Asserts the three
rendered shapes (plus the no-op clean-state path) by capturing every
``st.error`` / ``st.warning`` invocation on the stub.

Mirrors the streamlit-stubbing pattern in
:mod:`tests.test_void_furnace_ui.test_flow_detail` (a stub class with a
``calls`` list + a context-manager factory for the few container-style
APIs the banner does NOT use). Direct function call -- no AppTest.
"""

from __future__ import annotations

import sys
from collections.abc import Iterator
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import Any

import pytest

from void_furnace.operator_overrides import OperatorOverrideRow, OperatorOverridesLedger


class _StreamlitStub:
    """Minimal `streamlit`-shaped stub.

    Each attribute lookup returns a callable that records the call into
    ``self.calls`` as ``(name, args, kwargs)``. The banner only uses
    ``st.error`` / ``st.warning`` (with a single positional body string)
    so we don't need context-manager helpers here.
    """

    def __init__(self) -> None:
        self.calls: list[tuple[str, tuple[Any, ...], dict[str, Any]]] = []
        self.session_state: dict[str, Any] = {}

    def _record(self, name: str) -> Any:
        def _inner(*args: Any, **kwargs: Any) -> Any:
            self.calls.append((name, args, kwargs))
            return None

        return _inner

    def __getattr__(self, name: str) -> Any:
        if name == "session_state":
            return self.session_state
        return self._record(name)

    def calls_named(self, name: str) -> list[tuple[str, tuple[Any, ...], dict[str, Any]]]:
        """Return only the recorded calls whose name matches."""
        return [c for c in self.calls if c[0] == name]


@pytest.fixture
def streamlit_stub(monkeypatch: pytest.MonkeyPatch) -> Iterator[_StreamlitStub]:
    """Install the streamlit stub into ``sys.modules['streamlit']``.

    The banner imports `streamlit as st` at module load, so we need the
    stub installed BEFORE any reload of ``void_furnace_ui._banner``. We
    swap ``streamlit`` in sys.modules and then reload the banner module
    so the ``st`` reference inside it resolves to the stub.
    """
    stub = _StreamlitStub()
    fake_streamlit = ModuleType("streamlit")
    fake_streamlit.__getattr__ = stub.__getattr__  # type: ignore[attr-defined]
    # Eagerly expose the attribute names the banner uses so direct
    # attribute access (not __getattr__) also works.
    for name in ("error", "warning", "markdown", "caption"):
        setattr(fake_streamlit, name, stub._record(name))
    monkeypatch.setitem(sys.modules, "streamlit", fake_streamlit)

    # Drop the cached banner module so its `import streamlit as st`
    # picks up the stub on next import.
    monkeypatch.delitem(sys.modules, "void_furnace_ui._banner", raising=False)

    yield stub


def _row(action: str, ts: str, reason: str) -> OperatorOverrideRow:
    """Construct an OperatorOverrideRow with the minimum-required fields."""
    return OperatorOverrideRow(
        ulid="01K000000000000000000000",
        ts=ts,
        action=action,
        operator="operator",
        issue_number=None,
        repo=None,
        prev_label=None,
        reason=reason,
    )


def _patched_banner(
    monkeypatch: pytest.MonkeyPatch,
    *,
    paused: bool,
    latest_pause: OperatorOverrideRow | None,
    latest_resume: OperatorOverrideRow | None,
) -> tuple[Any, OperatorOverridesLedger]:
    """Import (or reimport) the banner module with operator_actions +
    ledger stubbed, then return ``(module, ledger)`` so the caller can
    invoke ``render_pause_banner(ledger)``.

    The ledger instance is real (real disk path under ``tmp_path``) but
    its ``latest_pause`` / ``latest_resume`` methods are replaced with
    callables that return the canned values -- so the banner exercises
    the public ledger contract without needing real JSONL writes.
    """
    import void_furnace_ui._banner as banner_mod  # noqa: PLC0415

    monkeypatch.setattr(banner_mod.operator_actions, "is_factory_paused", lambda **_kw: paused)

    # Use a temp ledger path -- the banner only calls latest_pause /
    # latest_resume on it, which we monkeypatch below, so the disk path
    # doesn't actually have to exist.
    ledger = OperatorOverridesLedger(Path("/tmp_unused_path_overrides.jsonl"))
    monkeypatch.setattr(ledger, "latest_pause", lambda: latest_pause)
    monkeypatch.setattr(ledger, "latest_resume", lambda: latest_resume)
    return banner_mod, ledger


def test_banner_paused_with_jsonl_row(
    streamlit_stub: _StreamlitStub,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """is_factory_paused=True + ledger.latest_pause() returns a row.

    Assert one ``st.error`` call whose body contains the operator name,
    timestamp, and reason fields from the row.
    """
    pause_row = _row(
        action="pause",
        ts="2026-05-25T12:34:56+00:00",
        reason="ops break for retro",
    )
    banner_mod, ledger = _patched_banner(
        monkeypatch,
        paused=True,
        latest_pause=pause_row,
        latest_resume=None,
    )

    banner_mod.render_pause_banner(ledger)

    error_calls = streamlit_stub.calls_named("error")
    warning_calls = streamlit_stub.calls_named("warning")
    assert len(error_calls) == 1
    assert warning_calls == []

    body = error_calls[0][1][0]
    assert pause_row.operator in body
    assert pause_row.ts in body
    assert pause_row.reason in body


def test_banner_paused_no_jsonl_row(
    streamlit_stub: _StreamlitStub,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """is_factory_paused=True + ledger.latest_pause() returns None.

    Assert one ``st.error`` call whose body contains "paused via CLI"
    (or similar marker) so the operator knows the timer is disabled but
    no JSONL audit row exists.
    """
    banner_mod, ledger = _patched_banner(
        monkeypatch,
        paused=True,
        latest_pause=None,
        latest_resume=None,
    )

    banner_mod.render_pause_banner(ledger)

    error_calls = streamlit_stub.calls_named("error")
    warning_calls = streamlit_stub.calls_named("warning")
    assert len(error_calls) == 1
    assert warning_calls == []

    body = error_calls[0][1][0]
    # Allow either casing of the "paused via CLI" / "no JSONL" markers
    # that the banner uses to signal the missing-context case.
    body_lower = body.lower()
    assert "paused via cli" in body_lower or "no jsonl" in body_lower


def test_banner_state_mismatch_warning(
    streamlit_stub: _StreamlitStub,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """is_factory_paused=False + latest_pause newer than latest_resume.

    JSONL says paused but systemctl says active -- the D6 mismatch
    case. Assert one ``st.warning`` call (and no error).
    """
    pause_row = _row(
        action="pause",
        ts="2026-05-25T14:00:00+00:00",
        reason="paused via UI",
    )
    resume_row = _row(
        action="resume",
        ts="2026-05-25T13:00:00+00:00",  # earlier than pause
        reason="earlier resume",
    )
    banner_mod, ledger = _patched_banner(
        monkeypatch,
        paused=False,
        latest_pause=pause_row,
        latest_resume=resume_row,
    )

    banner_mod.render_pause_banner(ledger)

    error_calls = streamlit_stub.calls_named("error")
    warning_calls = streamlit_stub.calls_named("warning")
    assert error_calls == []
    assert len(warning_calls) == 1

    body = warning_calls[0][1][0]
    assert pause_row.reason in body


def test_banner_clean_state(
    streamlit_stub: _StreamlitStub,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """is_factory_paused=False + no stale pause -> banner silent.

    No JSONL pause row OR the latest resume is newer than the latest
    pause: ``render_pause_banner`` must NOT call ``st.error`` or
    ``st.warning`` so the operator's normal page render is uncluttered.
    """
    # Case 1: no rows at all.
    banner_mod, ledger = _patched_banner(
        monkeypatch,
        paused=False,
        latest_pause=None,
        latest_resume=None,
    )
    banner_mod.render_pause_banner(ledger)
    assert streamlit_stub.calls_named("error") == []
    assert streamlit_stub.calls_named("warning") == []

    # Case 2: pause followed by a later resume (normal "running" state).
    pause_row = _row(
        action="pause",
        ts="2026-05-25T10:00:00+00:00",
        reason="earlier pause",
    )
    resume_row = _row(
        action="resume",
        ts="2026-05-25T11:00:00+00:00",  # newer than pause
        reason="resumed cleanly",
    )
    streamlit_stub.calls.clear()
    banner_mod, ledger = _patched_banner(
        monkeypatch,
        paused=False,
        latest_pause=pause_row,
        latest_resume=resume_row,
    )
    banner_mod.render_pause_banner(ledger)
    assert streamlit_stub.calls_named("error") == []
    assert streamlit_stub.calls_named("warning") == []


def test_deployed_version_renders_sha_and_harness(
    streamlit_stub: _StreamlitStub,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """render_deployed_version emits one st.caption carrying the short sha
    + the active harness version."""
    import void_furnace_ui._banner as banner_mod  # noqa: PLC0415
    from void_furnace_ui.services.deployed_version import DeployedVersion  # noqa: PLC0415

    monkeypatch.setattr(
        banner_mod,
        "deployed_version",
        lambda _root: DeployedVersion(
            factory_sha="abc1234",
            harness_version="v3",
            active_models={},
            runtime_info=None,
        ),
    )
    config = SimpleNamespace(repo_root=Path("/unused"))
    banner_mod.render_deployed_version(config)  # type: ignore[arg-type]

    caption_calls = streamlit_stub.calls_named("caption")
    assert len(caption_calls) == 1
    body = caption_calls[0][1][0]
    assert "abc1234" in body
    assert "v3" in body


def test_deployed_version_unknown_sha_renders_unknown(
    streamlit_stub: _StreamlitStub,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An unresolvable sha renders 'unknown' rather than hiding the line."""
    import void_furnace_ui._banner as banner_mod  # noqa: PLC0415
    from void_furnace_ui.services.deployed_version import DeployedVersion  # noqa: PLC0415

    monkeypatch.setattr(
        banner_mod,
        "deployed_version",
        lambda _root: DeployedVersion(
            factory_sha=None,
            harness_version="unknown",
            active_models={},
            runtime_info=None,
        ),
    )
    config = SimpleNamespace(repo_root=Path("/unused"))
    banner_mod.render_deployed_version(config)  # type: ignore[arg-type]

    caption_calls = streamlit_stub.calls_named("caption")
    assert len(caption_calls) == 1
    assert "unknown" in caption_calls[0][1][0]


def test_deployed_version_renders_models_line(
    streamlit_stub: _StreamlitStub,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When active_models is non-empty a second caption line shows per-role model strings."""
    import void_furnace_ui._banner as banner_mod  # noqa: PLC0415
    from void_furnace_ui.services.deployed_version import DeployedVersion  # noqa: PLC0415

    monkeypatch.setattr(
        banner_mod,
        "deployed_version",
        lambda _root: DeployedVersion(
            factory_sha="abc1234",
            harness_version="v4",
            active_models={
                "coder": "llamacpp_agentic:qwen3-coder-30b",
                "triage": "llamacpp:general-35b",
            },
            runtime_info=None,
        ),
    )
    config = SimpleNamespace(repo_root=Path("/unused"))
    banner_mod.render_deployed_version(config)  # type: ignore[arg-type]

    caption_calls = streamlit_stub.calls_named("caption")
    assert len(caption_calls) == 2
    models_line = caption_calls[1][1][0]
    assert "Models:" in models_line
    assert "llamacpp_agentic:qwen3-coder-30b" in models_line
    assert "llamacpp:general-35b" in models_line


def test_deployed_version_renders_runtime_when_server_up(
    streamlit_stub: _StreamlitStub,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When runtime_info.server_up is True a runtime caption shows live params."""
    import void_furnace_ui._banner as banner_mod  # noqa: PLC0415
    from void_furnace_ui.services.deployed_version import (  # noqa: PLC0415
        DeployedVersion,
        RuntimeInfo,
    )

    monkeypatch.setattr(
        banner_mod,
        "deployed_version",
        lambda _root: DeployedVersion(
            factory_sha="abc1234",
            harness_version="v4",
            active_models={},
            runtime_info=RuntimeInfo(
                server_up=True,
                lifecycle_mode="keep-resident",
                resident_model="qwen3-coder-30b",
                ctx_size=16384,
                batch_size=2048,
                n_cpu_moe=24,
                kv_cache_type="q8_0",
            ),
        ),
    )
    config = SimpleNamespace(repo_root=Path("/unused"))
    banner_mod.render_deployed_version(config)  # type: ignore[arg-type]

    caption_calls = streamlit_stub.calls_named("caption")
    # Line 1: sha/harness. Line 2: runtime (no models because active_models={}).
    assert len(caption_calls) == 2
    runtime_line = caption_calls[1][1][0]
    assert "Runtime:" in runtime_line
    assert "keep-resident" in runtime_line
    assert "16,384" in runtime_line  # ctx_size with comma formatting
    assert "q8_0" in runtime_line


def test_deployed_version_runtime_not_reachable_renders_fallback(
    streamlit_stub: _StreamlitStub,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When server_up is False the runtime line shows the fallback caption."""
    import void_furnace_ui._banner as banner_mod  # noqa: PLC0415
    from void_furnace_ui.services.deployed_version import (  # noqa: PLC0415
        DeployedVersion,
        RuntimeInfo,
    )

    monkeypatch.setattr(
        banner_mod,
        "deployed_version",
        lambda _root: DeployedVersion(
            factory_sha="abc1234",
            harness_version="v4",
            active_models={},
            runtime_info=RuntimeInfo(
                server_up=False,
                lifecycle_mode="keep-resident",
                resident_model=None,
                ctx_size=None,
                batch_size=None,
                n_cpu_moe=None,
                kv_cache_type=None,
            ),
        ),
    )
    config = SimpleNamespace(repo_root=Path("/unused"))
    banner_mod.render_deployed_version(config)  # type: ignore[arg-type]

    caption_calls = streamlit_stub.calls_named("caption")
    assert len(caption_calls) == 2
    runtime_line = caption_calls[1][1][0]
    assert "not reachable" in runtime_line
    assert "keep-resident" in runtime_line
