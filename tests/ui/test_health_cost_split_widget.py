"""AppTest for the Health page Source-split cost widget (Phase M-late ML2 #121).

The Health page's Section 3 (Cost) renders a "Source split (lifetime)"
sub-block: two ``st.metric`` widgets — one for production iteration
ticks, one for benchmarks + compare invocations — sourced from
:func:`void_furnace_ui.services.cost_split.cost_split_by_source` against
``cost_ledger.jsonl``. Plan §6 D5 calls this split out explicitly.

**Why a NEW test file (not extending ``test_health_pause_resume.py``):**
The pause/resume file's helpers are tuned to the systemctl-mock setup
that the Pause/Resume card needs; the cost-split widget needs nothing
from that machinery (no systemctl mocking, no operator ledger seeding —
just a seeded ``cost_ledger.jsonl`` under ``VF_TELEMETRY_DIR``).
Cramming both concerns into one file would entangle two unrelated mock
setups and obscure which assertions belong to which feature. A separate
file keeps each test's prerequisites legible and matches the pattern
``test_3_benchmarks.py`` uses for the sibling Benchmarks page.

**Test-framework choice:** in-process ``streamlit.testing.v1.AppTest``,
same rationale as ``test_health_pause_resume.py`` -- no Playwright
dependency, monkeypatch at the subprocess boundary, ``main()``
executes for real so the widget wiring is exercised end-to-end (this
satisfies the
``code-quality.md §4 "New components require an integration test
through the production caller"`` rule).

Coverage:

* ``test_cost_split_widget_renders_mixed_ledger`` — a ``cost_ledger.jsonl``
  with both production (``iteration_id=<int>``) and benchmark (no
  ``iteration_id``) rows produces both metric labels with the
  correctly-summed dollar values.
* ``test_cost_split_widget_renders_zeros_for_empty_ledger`` — empty
  ledger -> both metrics render with the ``$0.0000`` formatted value
  (graceful degrade on fresh deploys; the widget is always visible).
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest

pytest.importorskip("streamlit")

from streamlit.testing.v1 import AppTest  # noqa: E402

from void_furnace_ui.services import operator_actions  # noqa: E402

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
    """Point VF_* env vars at ``tmp_path`` subdirs and return ``telemetry_dir``.

    Mirrors the helper in ``test_health_pause_resume.py`` but returns
    the telemetry dir (where ``cost_ledger.jsonl`` lives) rather than
    state, since this file's tests seed the ledger directly.
    """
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
    """Stub out the systemctl + which probes the Health page makes.

    The page renders independently of the systemctl branch (we don't
    care which Pause/Resume card variant shows up), but we still need
    the subprocess + which patches in place so the page doesn't shell
    out to the host's real systemctl during the test.
    """

    def fake_run(args: list[str], **_kw: Any) -> _FakeRun:
        # is-active returns 0 (running) so the pause card renders.
        # disable/enable shouldn't fire in these tests but return 0
        # defensively.
        return _FakeRun(returncode=0)

    monkeypatch.setattr(operator_actions.subprocess, "run", fake_run)
    monkeypatch.setattr(
        operator_actions.shutil,
        "which",
        lambda _bin: f"/usr/bin/{Path(_bin).name}",
    )


def _write_ledger(path: Path, rows: list[dict[str, Any]]) -> None:
    """Write ``rows`` as one JSON object per line under ``path``."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        "\n".join(json.dumps(r) for r in rows) + ("\n" if rows else ""),
        encoding="utf-8",
    )


def _find_split_metrics(at: AppTest) -> dict[str, str]:
    """Return ``{label: value}`` for the two source-split metrics.

    The Health page renders four ``st.metric`` widgets across its
    sections (usd_signal today, usd_signal this iteration, plus the
    two split metrics). We filter by label substring to isolate the
    two D5 widgets so this test is robust to other metrics being
    added later.
    """
    out: dict[str, str] = {}
    for m in at.metric:
        label = m.label or ""
        if "production (iteration ticks)" in label or "benchmarks + compare" in label:
            out[label] = m.value
    return out


# ----------------------------------------------------------------------
# Tests
# ----------------------------------------------------------------------


def test_cost_split_widget_renders_mixed_ledger(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Mixed production + benchmark ledger -> both metrics carry correct totals.

    Pins:
      1. Both labels render verbatim (operator-facing strings).
      2. Production sums only rows with int ``iteration_id``.
      3. Benchmark sums rows where ``iteration_id`` is missing / None.
      4. Dollar formatting is ``$<n>.<4 dp>``.
    """
    telemetry_dir = _install_state_dirs(monkeypatch, tmp_path)
    _install_systemctl_stub(monkeypatch)

    # 0.10 + 0.25 = $0.35 production; 0.40 + 0.05 = $0.45 benchmark.
    _write_ledger(
        telemetry_dir / "cost_ledger.jsonl",
        [
            {"usd_signal": 0.10, "iteration_id": 4},
            {"usd_signal": 0.25, "iteration_id": 4},
            {"usd_signal": 0.40, "iteration_id": None},  # benchmark
            {"usd_signal": 0.05},  # benchmark (field absent)
        ],
    )

    at = AppTest.from_file(str(_HEALTH_PAGE), default_timeout=10)
    at.run()
    assert not at.exception

    metrics = _find_split_metrics(at)
    assert "production (iteration ticks)" in metrics, metrics
    assert "benchmarks + compare" in metrics, metrics
    assert metrics["production (iteration ticks)"] == "$0.3500"
    assert metrics["benchmarks + compare"] == "$0.4500"


def test_cost_split_widget_renders_zeros_for_empty_ledger(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Empty / absent ledger -> both metrics render as ``$0.0000``.

    The widget MUST render even when nothing has been spent (plan §6
    explicit: "Renders even when benchmark spend is zero so the shape
    stays visible on fresh deploys"). The empty-state ledger and the
    no-ledger-file-at-all path BOTH hit this zero render.
    """
    telemetry_dir = _install_state_dirs(monkeypatch, tmp_path)
    _install_systemctl_stub(monkeypatch)

    # Intentionally do NOT create cost_ledger.jsonl -- exercises the
    # absent-file branch in cost_split_by_source.
    assert not (telemetry_dir / "cost_ledger.jsonl").exists()

    at = AppTest.from_file(str(_HEALTH_PAGE), default_timeout=10)
    at.run()
    assert not at.exception

    metrics = _find_split_metrics(at)
    assert "production (iteration ticks)" in metrics, metrics
    assert "benchmarks + compare" in metrics, metrics
    assert metrics["production (iteration ticks)"] == "$0.0000"
    assert metrics["benchmarks + compare"] == "$0.0000"
