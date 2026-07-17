"""Benchmarks page — recent benchmark + compare runs (Phase M-late ML2 #121).

Single section: a compact dataframe of the most-recent ~20 runs
discovered under ``harness/_tmp/benchmark-*/`` and
``harness/_tmp/compare-*/``. Reads only -- the page never mutates the
substrate. Empty-state caption fires when ``harness/_tmp/`` is empty
(fresh deploy, no operator clicks of M.3 / M.6b yet).

Mirrors the Health page's structural conventions: ``st_autorefresh``
at 30s cadence, one ``st.dataframe`` element per section. The page
title shows in the sidebar via the ``st.Page(..., title="Benchmarks")``
registration in ``app.py``.
"""

from __future__ import annotations

from datetime import UTC, datetime

import streamlit as st
from streamlit_autorefresh import st_autorefresh  # type: ignore[import-untyped]

from void_furnace.harness.loader import harness_root
from void_furnace_ui.services._dwell import format_age
from void_furnace_ui.services.benchmark_inventory import (
    BenchmarkRun,
    collect_benchmark_runs,
)

# `st.set_page_config` is called once in `app.py` (entry script); see
# the comment in `pages/1_Operator.py` for rationale.
st_autorefresh(interval=30_000, key="benchmarks_refresh")


def _started_age_seconds(started_at_iso: str, now_utc: datetime) -> int | None:
    """Seconds between ``started_at_iso`` and ``now_utc``; ``None`` on parse fail.

    The producer writes either ``"2026-05-29T20:42:01Z"`` (RFC3339 with
    ``Z`` suffix) or ``"2026-05-29T20:42:01+00:00"`` (Python
    ``datetime.now(UTC).isoformat()``). Both round-trip through
    ``fromisoformat`` once we normalize ``Z`` -> ``+00:00``. Negative
    deltas (clock skew or test fixtures with future dates) clamp to 0.
    """
    if not started_at_iso:
        return None
    try:
        started = datetime.fromisoformat(started_at_iso.replace("Z", "+00:00"))
    except ValueError:
        return None
    delta = (now_utc - started).total_seconds()
    return max(0, int(delta))


def _fmt_optional_float(value: float | None, digits: int = 4) -> str:
    """Render an optional float; ``None`` -> ``"—"``."""
    if value is None:
        return "—"
    return f"{value:.{digits}f}"


def _fmt_csv(values: tuple[str, ...]) -> str:
    """Render a tuple as a comma-separated list; empty -> ``"—"``."""
    if not values:
        return "—"
    return ", ".join(values)


def _fmt_started_at(run: BenchmarkRun, now_utc: datetime) -> str:
    """Render ``started_at`` as a relative ``"<age> ago"`` string.

    Falls back to the raw ISO substring when parsing fails so the
    operator still sees something rather than ``"—"``.
    """
    age = _started_age_seconds(run.started_at, now_utc)
    if age is None:
        return run.started_at[:19] if run.started_at else "—"
    return f"{format_age(age)} ago"


def _render_runs_table(runs: tuple[BenchmarkRun, ...]) -> None:
    """Render the recent-runs section.

    Empty-state caption when ``runs`` is empty (substrate has no
    matching directories yet); compact dataframe otherwise. Column
    order mirrors plan §7 Step 2 Produces: kind / started_at / role /
    models / judges / n_rows / mean_score / total_cost / report path.
    """
    st.subheader("Recent benchmark + compare runs")
    if not runs:
        st.caption("No benchmark or compare runs yet — run M.3 or M.6b to populate.")
        return
    st.caption(f"Last {len(runs)} run(s), newest first")

    now_utc = datetime.now(UTC)
    rows = [
        {
            "kind": run.kind,
            "started_at": _fmt_started_at(run, now_utc),
            "role": run.role or "—",
            "models": _fmt_csv(run.models),
            "judges": _fmt_csv(run.judges),
            "n_rows": run.n_rows,
            "mean_score": _fmt_optional_float(run.mean_score, digits=2),
            "total_cost": _fmt_optional_float(run.total_cost, digits=4),
            "report": str(run.report_path),
        }
        for run in runs
    ]
    st.dataframe(
        rows,
        use_container_width=True,
        hide_index=True,
    )


def main() -> None:
    st.title("Benchmarks")
    runs = collect_benchmark_runs(harness_root())
    _render_runs_table(runs)


main()
