"""Health page — status banner + timer + cost + ticks + iterations + pause card.

30s autorefresh. Mirrors `scripts/_dashboard.sh` § 3+4 semantics for
the green/red status banner. Iteration tracking — formerly its own
page — lives here under a sub-section with a summary table and an
inline detail expander triggered by row-click selection.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import streamlit as st
from streamlit_autorefresh import st_autorefresh  # type: ignore[import-untyped]

from void_furnace.config import Config
from void_furnace.operator_overrides import OperatorOverridesLedger
from void_furnace_ui._banner import (
    render_autoresearch_status,
    render_deployed_version,
    render_pause_banner,
)
from void_furnace_ui._render import heartbeat_color
from void_furnace_ui.services import operator_actions
from void_furnace_ui.services._gh import GhRunner
from void_furnace_ui.services._ledger import get_operator_ledger
from void_furnace_ui.services.cost_split import cost_split_by_source
from void_furnace_ui.services.iterations_view import (
    IterationDetail,
    IterationRow,
    get_iteration_detail,
    list_iterations,
)
from void_furnace_ui.services.red_flags import collect_red_flags
from void_furnace_ui.services.system_metrics import collect_system_metrics

# `st.set_page_config` is called once in `app.py` (entry script); see
# the comment in `pages/1_Operator.py` for rationale.
st_autorefresh(interval=30_000, key="health_refresh")


def _read_recent_ticks(ticks_path: Path, n: int = 10) -> list[dict[str, Any]]:
    """Return the last `n` parseable rows of `ticks.jsonl` (most-recent last)."""
    try:
        if not ticks_path.exists():
            return []
        raw = ticks_path.read_text(encoding="utf-8")
    except OSError:
        return []
    rows: list[dict[str, Any]] = []
    for line in raw.splitlines():
        if not line.strip():
            continue
        try:
            row = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(row, dict):
            rows.append(
                {
                    "ts": row.get("ts", ""),
                    "action": row.get("action", ""),
                    "decision": row.get("decision", ""),
                    "duration_ms": row.get("duration_ms", ""),
                    "issue_number": row.get("issue_number", ""),
                }
            )
    return rows[-n:]


def _read_recent_cost_rows(ledger_path: Path, n: int = 5) -> list[dict[str, Any]]:
    """Return the last `n` parseable rows of `cost_ledger.jsonl`."""
    try:
        if not ledger_path.exists():
            return []
        raw = ledger_path.read_text(encoding="utf-8")
    except OSError:
        return []
    rows: list[dict[str, Any]] = []
    for line in raw.splitlines():
        if not line.strip():
            continue
        try:
            row = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(row, dict):
            rows.append(row)
    return rows[-n:]


def _live_usd_signal_for_iteration(ledger_path: Path, iteration_id: int) -> float:
    """Sum ``usd_signal`` from ``cost_ledger.jsonl`` filtered by ``iteration_id``.

    LIVE recompute -- does NOT read the ``iteration_aggregates``
    cache, which is only refreshed by :meth:`IterationsLedger.record_end`
    and reports ``$0`` for the duration of any in-flight iteration.
    """
    if not ledger_path.exists():
        return 0.0
    total = 0.0
    try:
        raw = ledger_path.read_text(encoding="utf-8")
    except OSError:
        return 0.0
    for line in raw.splitlines():
        if not line.strip():
            continue
        try:
            row = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(row, dict):
            continue
        row_iter = row.get("iteration_id")
        # isinstance(True, int) is True -- reject bools explicitly.
        if not isinstance(row_iter, int) or isinstance(row_iter, bool):
            continue
        if row_iter != iteration_id:
            continue
        signal = row.get("usd_signal")
        if isinstance(signal, int | float) and not isinstance(signal, bool):
            total += float(signal)
    return total


def _open_iteration_summary(config: Config) -> tuple[int, float] | None:
    """Return ``(iteration_id, live_total_usd_signal)`` for the open iteration, or None."""
    rows = list_iterations(config.db_path, limit=1)
    if not rows:
        return None
    head = rows[0]
    if head.ended_at is not None:
        return None
    live_usd = _live_usd_signal_for_iteration(config.cost_ledger_path, head.iteration_id)
    return head.iteration_id, live_usd


def _fmt_wall_clock(seconds: float) -> str:
    if seconds <= 0:
        return "—"
    total = int(seconds)
    h, rem = divmod(total, 3600)
    m, s = divmod(rem, 60)
    if h:
        return f"{h}h{m:02d}m{s:02d}s"
    if m:
        return f"{m}m{s:02d}s"
    return f"{s}s"


def _fmt_seed_issues(seeds: tuple[int, ...]) -> str:
    if not seeds:
        return "—"
    if len(seeds) <= 4:
        return ",".join(f"#{n}" for n in seeds)
    head = ",".join(f"#{n}" for n in seeds[:3])
    return f"{head},+{len(seeds) - 3}"


def _fmt_short_sha(sha: str | None, length: int = 12) -> str:
    if not sha:
        return "—"
    return sha[:length]


def _fmt_short_version(version: str | None, length: int = 7) -> str:
    if not version:
        return "—"
    return version[:length]


def _render_iterations_section(config: Config, rows: tuple[IterationRow, ...]) -> None:
    """Iterations summary table + inline detail expander.

    Row-click sets ``st.session_state["iterations_selected"]`` and the
    detail expander renders inline below the table (same shape Flow
    uses on the landing page). No internal autorefresh — the page-wide
    30s ``health_refresh`` covers it.
    """
    st.subheader(f"Iterations ({len(rows)})")
    if not rows:
        st.caption(
            "No iterations on record yet. Start one via "
            "`void_furnace iteration start --seed-issues <N> [...]`."
        )
        return

    table = [
        {
            "id": r.iteration_id,
            "started_at": (r.started_at or "")[:19],
            "ended_at": (r.ended_at or "")[:19] if r.ended_at else "(open)",
            "wall_clock": _fmt_wall_clock(r.wall_clock_s),
            "seed_issues": _fmt_seed_issues(r.seed_issues),
            "PRs/issues": f"{r.prs_merged}/{r.issues_processed}",
            "escalations": r.escalations_needs_human,
            "usd_signal": f"${r.total_usd_signal:.4f}",
            "tokens (in/out/cache)": (
                f"{r.total_input_tokens}/{r.total_output_tokens}/{r.total_cache_read_tokens}"
            ),
            "governance_sha": _fmt_short_sha(r.governance_sha),
            "factory_version": _fmt_short_version(r.factory_version),
            "score": r.score_status,
        }
        for r in rows
    ]
    # Browse-only dataframe. We do NOT use ``on_select="rerun"`` here:
    # Streamlit 1.57 doesn't reliably register canvas-click events on a
    # keyless dataframe (the dataframe needs a ``key=`` for that), but
    # under our always-render layout adding ``key=`` triggers
    # StreamlitDuplicateElementKey on rerun. The selectbox below is the
    # reliable picker; the dataframe stays browse-only.
    st.dataframe(
        table,
        use_container_width=True,
        hide_index=True,
    )

    st.caption(
        "score column reads `iteration_score`. PROVISIONAL until Day-3 (Step 5) "
        "populates the row. INVALID indicates `gates_passed=False`."
    )

    # ── Picker selectbox (reliable replacement for dataframe row-click) ─
    choices: list[str] = ["(none)"] + [
        f"#{r.iteration_id} — {(r.started_at or '')[:10]}" for r in rows
    ]
    picked = st.selectbox(
        "Open iteration detail:",
        options=choices,
        index=0,
        key="iterations_picker",
    )
    if picked == "(none)":
        st.session_state.pop("iterations_selected", None)
        return
    # Parse "#N — ..." back to the iteration_id.
    try:
        iter_id = int(picked.split()[0].lstrip("#"))
    except (ValueError, IndexError):
        return
    st.session_state["iterations_selected"] = iter_id

    # ── Inline detail expander ─────────────────────────────────────
    detail = get_iteration_detail(config.db_path, iter_id)
    if detail is None:
        st.session_state.pop("iterations_selected", None)
        return
    _render_iteration_detail(config, detail)


def _render_iteration_detail(config: Config, detail: IterationDetail) -> None:
    """Inline expander for one iteration's full detail bundle."""
    with st.expander(f"Iteration #{detail.iteration_id} — detail", expanded=True):
        if st.button("Close detail", key="iter_detail_close"):
            # Reset both the picker widget state and the cached selection
            # so the next render shows no detail.
            st.session_state["iterations_picker"] = "(none)"
            st.session_state.pop("iterations_selected", None)
            st.rerun()

        cols = st.columns(4)
        cols[0].metric("started_at", (detail.started_at or "—")[:19])
        cols[1].metric("ended_at", (detail.ended_at or "(open)")[:19])
        cols[2].metric("factory_version", _fmt_short_version(detail.factory_version))
        cols[3].metric("target_version", _fmt_short_version(detail.target_version))

        st.markdown(
            f"**governance_sha:** `{_fmt_short_sha(detail.governance_sha, length=40)}`  \n"
            f"**parent_iteration_id:** "
            f"{detail.parent_iteration_id if detail.parent_iteration_id is not None else '—'}  \n"
            f"**seed_issues:** {_fmt_seed_issues(detail.seed_issues)}"
        )
        if detail.notes:
            st.markdown(f"**notes:** {detail.notes}")

        st.markdown("**Aggregates**")
        if detail.aggregates is None:
            st.caption("(no aggregates row yet — seed row pending)")
        else:
            skip = {"iteration_id", "computed_at"}
            agg_rows = [
                {"metric": k, "value": v} for k, v in detail.aggregates.items() if k not in skip
            ]
            st.dataframe(agg_rows, use_container_width=True, hide_index=True)

        st.markdown("**Score**")
        score = detail.score
        if score is None:
            st.info("No iteration_score row yet. PROVISIONAL until Day-3 (Step 5) populates this.")
        else:
            col1, col2, col3 = st.columns(3)
            col1.metric("provisional", "yes" if score.provisional else "no")
            col2.metric("gates_passed", "yes" if score.gates_passed else "no")
            col3.metric(
                "hi_compliance_ratio",
                f"{score.hi_compliance_ratio:.3f}"
                if score.hi_compliance_ratio is not None
                else "—",
            )
            if score.notes:
                st.markdown(f"**notes:** {score.notes}")

            st.markdown("*Gate failures*")
            if not score.gate_failures:
                st.caption("(none)")
            else:
                st.json(score.gate_failures)

            st.markdown("*Per-HI breakdown*")
            if not score.hi_breakdown:
                st.caption("(empty — Day-3 populates this)")
            elif isinstance(score.hi_breakdown, list):
                st.dataframe(score.hi_breakdown, use_container_width=True)
            else:
                st.json(score.hi_breakdown)

            st.markdown("*Diagnostics*")
            if not score.diagnostics:
                st.caption("(none)")
            elif isinstance(score.diagnostics, list):
                st.dataframe(score.diagnostics, use_container_width=True)
            else:
                st.json(score.diagnostics)

        st.caption(
            f"Underlying telemetry: `{config.runs_dir}` (per-run dirs) · "
            f"`{config.iterations_path.name}` (events) · "
            f"`{config.cost_ledger_path.name}` (cost)"
        )


def _render_pause_resume_card(
    config: Config,
    ledger: OperatorOverridesLedger,
    *,
    paused: bool,
) -> None:
    """Render the prominent Pause / Resume action card on Health.

    Per plan §D1, the INVERSE of the Flow escalate expander: pause/resume
    gets maximum visibility (a top-level container with border, large
    status indicator) because the cost of forgetting "factory is paused"
    is higher than the cost of one extra click.
    """
    # Success messages from a prior click are stashed in session_state
    # and consumed here on the post-rerun render. We rerun after a
    # successful pause/resume so the app-wide banner at the top of
    # ``main()`` re-evaluates against systemctl's NEW state instead of
    # the pre-click reading; without the rerun, the banner shows stale
    # state on the same page and only corrects on the next 30s tick.
    msg_key = "pause_resume_pending_msg"
    with st.container(border=True):
        st.markdown("### Factory tick scheduler")
        if msg_key in st.session_state:
            st.success(st.session_state.pop(msg_key))
        if paused:
            st.markdown("**Status:** 🔴 Paused — factory.timer disabled")
            resume_reason = st.text_area(
                "Reason (required)",
                key="resume_reason",
                height=60,
            )
            if st.button(
                "▶️ Resume factory",
                key="resume_btn",
                disabled=not bool(resume_reason.strip()),
            ):
                try:
                    resume_result = operator_actions.resume_factory(
                        reason=resume_reason,
                        ledger=ledger,
                    )
                except operator_actions.ResumeError as exc:
                    st.error(f"Resume failed: {exc}")
                except operator_actions.SystemctlUnavailable as exc:
                    st.error(f"systemctl unavailable: {exc}")
                except ValueError as exc:
                    st.error(f"Invalid reason: {exc}")
                else:
                    st.session_state[msg_key] = (
                        f"Resumed factory.timer. Ledger row {resume_result.ledger_row_ulid}."
                    )
                    st.session_state.pop("resume_reason", None)
                    st.rerun()
        else:
            st.markdown("**Status:** 🟢 Running — factory.timer enabled")
            pause_reason = st.text_area(
                "Reason (required)",
                key="pause_reason",
                height=60,
            )
            if st.button(
                "⏸️ Pause factory",
                key="pause_btn",
                disabled=not bool(pause_reason.strip()),
                help=("Stops future scheduled ticks. Any tick currently in-flight will finish."),
            ):
                try:
                    pause_result = operator_actions.pause_factory(
                        reason=pause_reason,
                        ledger=ledger,
                    )
                except operator_actions.PauseError as exc:
                    st.error(f"Pause failed: {exc}")
                except operator_actions.SystemctlUnavailable as exc:
                    st.error(f"systemctl unavailable: {exc}")
                except ValueError as exc:
                    st.error(f"Invalid reason: {exc}")
                else:
                    st.session_state[msg_key] = (
                        f"Paused factory.timer. Ledger row {pause_result.ledger_row_ulid}."
                    )
                    st.session_state.pop("pause_reason", None)
                    st.rerun()


def _render_system_resources() -> None:
    """Host/WSL + GPU resource telemetry (Phase OMR Step 13).

    Reads :func:`collect_system_metrics` (Step 12: psutil CPU/mem +
    ``nvidia-smi`` GPU util/VRAM + a llama-server liveness flag). The
    page-wide 30s ``health_refresh`` re-runs ``main()``, so this section
    refreshes automatically — NO second autorefresh here.

    Fully defensive: every numeric field can be ``None`` (psutil /
    ``nvidia-smi`` absent or failed on an off-substrate dev box), so each
    metric falls back to an ``"unavailable"`` placeholder rather than
    rendering a raw ``None`` or crashing. ``collect_system_metrics`` is
    contracted never to raise (Step 12), but the call is wrapped anyway so
    a regression there can't take down the whole Health page.
    """
    st.subheader("System Resources (live)")
    try:
        metrics = collect_system_metrics()
    except Exception:  # noqa: BLE001 -- never crash the page; Step 12 contracts no-raise
        st.caption("system metrics unavailable")
        return

    col_cpu, col_mem = st.columns(2)
    if metrics.wsl_cpu_percent is None:
        col_cpu.metric("WSL CPU", "unavailable")
    else:
        col_cpu.metric("WSL CPU", f"{metrics.wsl_cpu_percent:.1f}%")

    if metrics.wsl_mem_used_gb is None or metrics.wsl_mem_total_gb is None:
        col_mem.metric("WSL memory", "unavailable")
    else:
        col_mem.metric(
            "WSL memory",
            f"{metrics.wsl_mem_used_gb:.1f} / {metrics.wsl_mem_total_gb:.1f} GB",
        )

    col_gpu, col_vram = st.columns(2)
    if metrics.gpu_util_percent is None:
        col_gpu.metric("GPU util", "unavailable")
    else:
        col_gpu.metric("GPU util", f"{metrics.gpu_util_percent}%")

    if metrics.gpu_vram_used_mb is None or metrics.gpu_vram_total_mb is None:
        col_vram.metric("GPU VRAM", "unavailable")
    else:
        col_vram.metric(
            "GPU VRAM",
            f"{metrics.gpu_vram_used_mb} / {metrics.gpu_vram_total_mb} MB",
        )

    # llama-server liveness — colored status markdown (mirror the timer style).
    if metrics.llama_server_up:
        st.markdown("**llama-server:** :green[● up]")
    else:
        st.markdown("**llama-server:** :red[● down]")

    st.caption(f"sampled at {metrics.sampled_at}")


def main() -> None:
    config = Config.from_env()
    gh_runner = GhRunner()
    ledger = get_operator_ledger(config)

    render_pause_banner(ledger)
    render_deployed_version(config)

    st.title("Health")

    flags = collect_red_flags(config, gh_runner)

    # ── Section 1: status banner ────────────────────────────────────
    is_red = flags.needs_human_count > 0 or flags.paused_count > 0 or flags.unkillable_24h_count > 0
    if is_red:
        st.error(
            f"🚩 needs-human: {flags.needs_human_count} · "
            f"paused: {flags.paused_count} · "
            f"unkillable (24h): {flags.unkillable_24h_count}"
        )
    else:
        st.success("✓ clean (0 needs-human · 0 paused · 0 unkillable in last 24h)")

    # Phase N Step N6: autoresearch status indicator. State + spend +
    # deferred-queue size on one line so the operator can glance at
    # the loop's health without leaving Health. Drill-in lives on the
    # ``/Autoresearch`` page.
    render_autoresearch_status(config)

    # ── Section 2: timer + heartbeat ───────────────────────────────
    st.subheader("Factory timer")
    col1, col2 = st.columns(2)
    with col1:
        if flags.timer_active is True:
            st.markdown("**Status:** :green[● active]")
        elif flags.timer_active is False:
            st.markdown("**Status:** :red[● inactive]")
        else:
            st.markdown("**Status:** :gray[● uncheckable (systemctl unavailable)]")

    with col2:
        age_s = flags.last_heartbeat_age_s
        color = heartbeat_color(age_s)
        if age_s is None:
            st.markdown(f"**Last heartbeat:** :{color}[none — no tick has reached dispatch yet]")
        else:
            payload_str = ""
            if flags.last_heartbeat_payload:
                action = flags.last_heartbeat_payload.get("action", "?")
                run_id = flags.last_heartbeat_payload.get("run_id", "-")
                payload_str = f" ({action}, run_id={run_id})"
            st.markdown(f"**Last heartbeat:** :{color}[{age_s}s ago]{payload_str}")

    if flags.last_tick_at:
        st.caption(f"Last tick at: {flags.last_tick_at}")

    # ── Section: System Resources (live) ──────────────────────────
    # Host/runtime health (WSL CPU/mem + GPU util/VRAM + llama-server
    # liveness) — paired with the timer/heartbeat since both answer
    # "is the box doing what we think?". Inherits the page-wide 30s
    # autorefresh; defensive when any metric is None (off-substrate).
    _render_system_resources()

    # ── Section 3: cost ────────────────────────────────────────────
    st.subheader("Cost")
    open_iteration = _open_iteration_summary(config)
    col_today, col_iter = st.columns(2)
    col_today.metric("usd_signal today", f"${flags.usd_signal_today:.4f}")
    if open_iteration is None:
        col_iter.metric("usd_signal this iteration", "no open iteration")
    else:
        iter_id, iter_usd = open_iteration
        col_iter.metric(
            f"usd_signal iteration #{iter_id}",
            f"${iter_usd:.4f}",
        )
    st.caption("synthetic OAuth-flavored signal, not a bill")

    # Phase M-late ML2 (#121) D5: source split — production iteration
    # ticks vs benchmark/compare invocations. Renders even when
    # benchmark spend is zero so the shape stays visible on fresh
    # deploys (#126 wires benchmark spend into cost_ledger; until then
    # the benchmark row reads $0.0000 by design).
    production_total, benchmark_total = cost_split_by_source(config.cost_ledger_path)
    st.markdown("**Source split (lifetime)**")
    split_col_prod, split_col_bench = st.columns(2)
    split_col_prod.metric("production (iteration ticks)", f"${production_total:.4f}")
    split_col_bench.metric("benchmarks + compare", f"${benchmark_total:.4f}")
    st.caption(
        "discriminator: `iteration_id` field; benchmark/compare rows have none. "
        "(#126 will append benchmark spend to the ledger)"
    )

    cost_rows = _read_recent_cost_rows(config.cost_ledger_path, n=5)
    if cost_rows:
        st.dataframe(cost_rows, use_container_width=True)
    else:
        st.caption("(no cost_ledger.jsonl rows yet)")

    # ── Section 4: last 10 ticks ──────────────────────────────────
    st.subheader("Last 10 ticks")
    ticks = _read_recent_ticks(config.ticks_path, n=10)
    if ticks:
        st.dataframe(ticks, use_container_width=True)
    else:
        st.caption("(no ticks.jsonl rows yet — timer has not fired)")

    # ── Section 5: iterations (formerly its own page) ─────────────
    iteration_rows = list_iterations(config.db_path)
    _render_iterations_section(config, iteration_rows)

    # ── Section 6: Pause / Resume action card ─────────────────────
    st.subheader("Operator actions")
    paused = operator_actions.is_factory_paused()
    _render_pause_resume_card(config, ledger, paused=paused)


main()
