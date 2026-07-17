"""AppTest for the Health page "System Resources (live)" section (Phase OMR Step 13).

The Health page renders a host/runtime telemetry section sourced from
:func:`void_furnace_ui.services.system_metrics.collect_system_metrics`
(Phase OMR Step 12): WSL CPU%/memory (psutil), RTX 4070 GPU util/VRAM
(``nvidia-smi``), and a llama-server liveness flag. Plan §7 Step 13 calls
this section out explicitly and demands it degrade gracefully (every
numeric field can be ``None`` off-substrate, where psutil/nvidia-smi are
absent or fail).

**Why a NEW test file (not extending an existing Health test):** mirrors
the rationale in ``test_health_cost_split_widget.py`` — the system-metrics
section needs nothing from the systemctl-mock machinery the Pause/Resume
tests carry, just a monkeypatched ``collect_system_metrics``. A separate
file keeps each test's prerequisites legible.

**Test-framework choice:** in-process ``streamlit.testing.v1.AppTest``,
same rationale as the sibling Health tests — no Playwright dependency,
monkeypatch at the service boundary, ``main()`` executes for real so the
section wiring is exercised end-to-end (satisfying
``code-quality.md §4 "New components require an integration test through
the production caller"``). Visual confirmation is deferred to the Step-18
operator UAT bundle (the live values need substrate state a fresh
Playwright session can't supply — the auth-gate downgrade rule).

Coverage:

* ``test_system_resources_renders_populated_metrics`` — a fully-populated
  ``SystemMetrics`` (llama up) renders the header, all four metric values,
  and the green up-indicator.
* ``test_system_resources_renders_placeholders_for_all_none`` — an
  all-None ``SystemMetrics`` (llama down) renders WITHOUT exception, shows
  the "unavailable" placeholders (no raw ``None`` anywhere), and the red
  down-indicator.
* ``test_system_resources_coexists_with_other_sections`` — the section
  renders alongside the existing Health sections without breaking the page.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest

pytest.importorskip("streamlit")

from streamlit.testing.v1 import AppTest  # noqa: E402

from void_furnace_ui.services import operator_actions  # noqa: E402
from void_furnace_ui.services.system_metrics import SystemMetrics  # noqa: E402

_HEALTH_PAGE = (
    Path(__file__).resolve().parent.parent.parent
    / "src"
    / "void_furnace_ui"
    / "pages"
    / "2_Health.py"
)


@dataclass
class _FakeRun:
    returncode: int
    stdout: str = ""
    stderr: str = ""


def _install_state_dirs(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    """Point VF_* env vars at ``tmp_path`` subdirs (so ``Config.from_env`` is hermetic)."""
    state_dir = tmp_path / "state"
    runs_dir = tmp_path / "runs"
    telemetry_dir = tmp_path / "telemetry"
    lock_dir = tmp_path / "lock"
    for d in (state_dir, runs_dir, telemetry_dir, lock_dir):
        d.mkdir()
    monkeypatch.setenv("VF_STATE_DIR", str(state_dir))
    monkeypatch.setenv("VF_RUNS_DIR", str(runs_dir))
    monkeypatch.setenv("VF_TELEMETRY_DIR", str(telemetry_dir))
    monkeypatch.setenv("VF_LOCK_DIR", str(lock_dir))
    monkeypatch.setenv("VF_TARGET_REPO", "aberson/void_furnace_calc")
    return telemetry_dir


def _install_systemctl_stub(monkeypatch: pytest.MonkeyPatch) -> None:
    """Stub systemctl + which so the page renders without shelling to the host.

    The system-resources section is independent of the Pause/Resume card,
    but the page still probes systemctl on render; these stubs keep it from
    touching the real binary.
    """

    def fake_run(args: list[str], **_kw: Any) -> _FakeRun:
        return _FakeRun(returncode=0)

    monkeypatch.setattr(operator_actions.subprocess, "run", fake_run)
    monkeypatch.setattr(
        operator_actions.shutil,
        "which",
        lambda _bin: f"/usr/bin/{Path(_bin).name}",
    )


def _patch_metrics(monkeypatch: pytest.MonkeyPatch, metrics: SystemMetrics) -> None:
    """Patch ``collect_system_metrics`` so the section renders fixed values.

    The Health page binds the name at import time
    (``from ...system_metrics import collect_system_metrics``).
    ``AppTest.from_file`` loads the page module fresh on each ``.run()``,
    which happens AFTER this monkeypatch is installed — so patching the
    attribute on the source module is picked up by the page's fresh import.
    Import-order-safe because the patch precedes ``at.run()``.
    """
    monkeypatch.setattr(
        "void_furnace_ui.services.system_metrics.collect_system_metrics",
        lambda *a, **k: metrics,
    )


def _populated_metrics() -> SystemMetrics:
    return SystemMetrics(
        wsl_cpu_percent=42.5,
        wsl_mem_used_gb=8.3,
        wsl_mem_total_gb=15.5,
        gpu_util_percent=73,
        gpu_vram_used_mb=6144,
        gpu_vram_total_mb=8192,
        llama_server_up=True,
        sampled_at="2026-06-05T12:34:56+00:00",
    )


def _all_none_metrics() -> SystemMetrics:
    return SystemMetrics(
        wsl_cpu_percent=None,
        wsl_mem_used_gb=None,
        wsl_mem_total_gb=None,
        gpu_util_percent=None,
        gpu_vram_used_mb=None,
        gpu_vram_total_mb=None,
        llama_server_up=False,
        sampled_at="2026-06-05T00:00:00+00:00",
    )


def _all_text(at: AppTest) -> str:
    """Concatenate every subheader / markdown / caption / metric label+value.

    Gives one searchable blob so a test can assert a value appears
    somewhere in the rendered section without coupling to exact widget
    indices.
    """
    chunks: list[str] = []
    for sh in at.subheader:
        chunks.append(sh.value or "")
    for md in at.markdown:
        chunks.append(md.value or "")
    for cap in at.caption:
        chunks.append(cap.value or "")
    for m in at.metric:
        chunks.append(m.label or "")
        chunks.append(str(m.value) if m.value is not None else "")
    return "\n".join(chunks)


def _resource_metrics(at: AppTest) -> dict[str, str]:
    """Return ``{label: value}`` for the System-Resources metric widgets."""
    wanted = {"WSL CPU", "WSL memory", "GPU util", "GPU VRAM"}
    out: dict[str, str] = {}
    for m in at.metric:
        label = m.label or ""
        if label in wanted:
            out[label] = str(m.value)
    return out


# ----------------------------------------------------------------------
# Tests
# ----------------------------------------------------------------------


def test_system_resources_renders_populated_metrics(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fully-populated metrics -> header + all four values + green up indicator."""
    _install_state_dirs(monkeypatch, tmp_path)
    _install_systemctl_stub(monkeypatch)
    _patch_metrics(monkeypatch, _populated_metrics())

    at = AppTest.from_file(str(_HEALTH_PAGE), default_timeout=10)
    at.run()
    assert not at.exception

    # Section header rendered.
    subheaders = [s.value for s in at.subheader]
    assert "System Resources (live)" in subheaders, subheaders

    # All four metric widgets carry the formatted values.
    metrics = _resource_metrics(at)
    assert metrics["WSL CPU"] == "42.5%"
    assert metrics["WSL memory"] == "8.3 / 15.5 GB"
    assert metrics["GPU util"] == "73%"
    assert metrics["GPU VRAM"] == "6144 / 8192 MB"

    # llama-server up indicator + sampled-at caption.
    blob = _all_text(at)
    assert ":green[● up]" in blob, blob
    assert "sampled at 2026-06-05T12:34:56+00:00" in blob, blob


def test_system_resources_renders_placeholders_for_all_none(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """All-None metrics (off-substrate) -> placeholders, no raw None, red down.

    The page MUST render cleanly on a dev box with no psutil/nvidia-smi/
    llama-server. Every numeric metric shows "unavailable" and the
    liveness indicator shows down; crucially, no literal "None" leaks into
    the section's rendered text.
    """
    _install_state_dirs(monkeypatch, tmp_path)
    _install_systemctl_stub(monkeypatch)
    _patch_metrics(monkeypatch, _all_none_metrics())

    at = AppTest.from_file(str(_HEALTH_PAGE), default_timeout=10)
    at.run()
    assert not at.exception

    metrics = _resource_metrics(at)
    assert metrics["WSL CPU"] == "unavailable"
    assert metrics["WSL memory"] == "unavailable"
    assert metrics["GPU util"] == "unavailable"
    assert metrics["GPU VRAM"] == "unavailable"

    # Down indicator present, up indicator absent.
    blob = _all_text(at)
    assert ":red[● down]" in blob, blob
    assert ":green[● up]" not in blob, blob

    # No raw None rendered in any System-Resources widget value.
    for value in metrics.values():
        assert "None" not in value, value


def test_system_resources_coexists_with_other_sections(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The new section renders alongside existing Health sections, page intact."""
    _install_state_dirs(monkeypatch, tmp_path)
    _install_systemctl_stub(monkeypatch)
    _patch_metrics(monkeypatch, _populated_metrics())

    at = AppTest.from_file(str(_HEALTH_PAGE), default_timeout=10)
    at.run()
    assert not at.exception

    subheaders = [s.value for s in at.subheader]
    # The new section is present...
    assert "System Resources (live)" in subheaders
    # ...and so are the pre-existing sections (page not broken).
    assert "Factory timer" in subheaders
    assert "Cost" in subheaders
