"""Autoresearch page -- browse proposals + per-proposal detail (Phase N Step N6).

Read-only window onto the autoresearch loop. Operators see:

* A banner row at the top: ACTIVE / PAUSED (driven by the N2 lock) and
  daily $ spent vs cap (driven by the N3 cost-attribution rolling 24h
  sum).
* A "Deferred proposals" table: one row per record under
  ``harness/improvements/`` joined against the lineage edge that the
  N5 Promotion Gate stamps with the disposition outcome.
* A per-proposal detail panel: the Improvement markdown, the
  benchmark_deltas / compare_results (when present on the edge), and
  the ``git diff harness/<parent> harness/<candidate>`` output.

Phase 2 §6.3 invariant: UI is observation, launcher is action. NO
approve / reject / promote buttons on this page -- the operator drives
the loop via the operator-launcher's autoresearch entries on ``:8503``.

30s autorefresh: the lineage + improvements directory change rarely
(proposer cycles are operator-triggered, gate runs once per cycle) but
the same cadence as the Health page keeps the surface familiar.

Implementation notes:

* Browse-only dataframe paired with a separate ``st.selectbox`` picker
  per
  ``feedback_streamlit_dataframe_picker_pattern``:
  Streamlit 1.57's ``on_select="rerun"`` is unreliable under always-
  render layouts; the selectbox is the reliable picker.
* The harness diff shells out to git rather than walking files in
  Python: git already knows how to diff arbitrary trees, the operator
  is already used to reading ``diff`` syntax, and the page renders the
  raw stdout via ``st.code(diff, language="diff")``.
* All filesystem reads happen at module-load / render time; nothing
  here ever writes the substrate.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

import streamlit as st
from streamlit_autorefresh import st_autorefresh  # type: ignore[import-untyped]

from void_furnace.autoresearch import cost_attribution, lock
from void_furnace.config import Config
from void_furnace.harness.loader import harness_root
from void_furnace.state import State
from void_furnace_ui._banner import render_deployed_version, render_pause_banner
from void_furnace_ui.services._ledger import get_operator_ledger
from void_furnace_ui.services.autoresearch_inventory import (
    AutoresearchProposal,
    collect_proposals,
    count_deferred,
)

# `st.set_page_config` is called once in `app.py` (entry script); see
# the comment in `pages/1_Operator.py` for rationale.
st_autorefresh(interval=30_000, key="autoresearch_refresh")

# Daily cost cap per plan §5.1 -- mirrors the N5 Promotion Gate's
# hard auto-pause threshold. Displayed on the banner so the operator
# can see headroom at a glance.
_DAILY_BUDGET_USD: float = 5.0


def _short_id(improvement_id: str, *, length: int = 8) -> str:
    """Last ``length`` chars of a ULID-shaped id; full id when shorter."""
    if len(improvement_id) <= length:
        return improvement_id
    return improvement_id[-length:]


def _derive_role(files_touched: list[str]) -> str:
    """Infer the role from the first files_touched entry; ``"—"`` on empty.

    The N0 :class:`Improvement` records cite ``files_touched`` like
    ``harness/v3/prompts/coder.md``. Lifting the second-to-last path
    segment is the cheapest available signal; produce ``"—"`` when the
    list is empty (still a valid proposal -- not every change targets
    a prompt file).
    """
    if not files_touched:
        return "—"
    first = files_touched[0]
    parts = first.rsplit("/", maxsplit=2)
    if len(parts) >= 2 and parts[-1].endswith(".md"):
        return parts[-2]
    return first


def _max_delta(deltas: dict[str, float] | None) -> float:
    """Return the maximum value in ``deltas`` or ``0.0`` when empty/None."""
    if not deltas:
        return 0.0
    return max(deltas.values())


def _fmt_outcome(outcome: str | None) -> str:
    """Render the outcome cell; ``None`` -> ``"(pending)"``."""
    if outcome is None:
        return "(pending)"
    return outcome


def _fmt_optional_float(value: float | None, digits: int = 4) -> str:
    """Render an optional float; ``None`` -> ``"—"``."""
    if value is None:
        return "—"
    return f"{value:.{digits}f}"


def _read_lock_state(config: Config) -> str | None:
    """Return the autoresearch lock holder name, or ``None`` if unlocked.

    Opens a fresh :class:`State` per page render and closes it
    immediately. Cheap (a single ``SELECT ... LIMIT 1``) and avoids
    holding the SQLite connection across the page's full render cycle.
    """
    try:
        with State(config.db_path) as state:
            return lock.is_held(state)
    except Exception:  # pragma: no cover -- defensive on substrate IO
        return None


def _read_daily_spent(config: Config) -> float:
    """Return the rolling-24h autoresearch $ spent. Defensive ``0.0`` on error."""
    try:
        with State(config.db_path) as state:
            return cost_attribution.daily_spent(state, config.cost_ledger_path)
    except Exception:  # pragma: no cover -- defensive on substrate IO
        return 0.0


def _render_banner(config: Config, deferred_count: int) -> None:
    """Render the top-of-page autoresearch status row.

    Three cells in a single row:

    1. **State.** PAUSED (holder = ``"operator-paused"``) vs ACTIVE
       (holder is anything else, including ``None``). Per plan §5.1:
       operator-paused is the only state that should block the loop;
       a missing holder means the loop is idle, not paused.
    2. **Spend.** rolling-24h $ vs the daily cap.
    3. **Queue.** number of records whose latest disposition is
       ``"deferred"``.
    """
    holder = _read_lock_state(config)
    if holder == "operator-paused":
        state_label = "🔴 PAUSED"
        state_color = "red"
    else:
        state_label = "🟢 ACTIVE"
        state_color = "green"
    spent = _read_daily_spent(config)
    cols = st.columns(3)
    cols[0].markdown(f"**State:** :{state_color}[{state_label}]")
    cols[1].markdown(f"**Daily spend:** ${spent:.4f} / ${_DAILY_BUDGET_USD:.2f}")
    cols[2].markdown(f"**Deferred queue:** {deferred_count}")


def _render_proposals_table(proposals: tuple[AutoresearchProposal, ...]) -> None:
    """Render the deferred-queue dataframe.

    Empty state caption fires when ``proposals`` is empty (fresh deploy,
    proposer hasn't been run yet). Operators see column order matching
    plan §5.3: id (short) / ts / title / role / score_delta_max /
    total_cycle_cost / outcome.
    """
    st.subheader("Proposals")
    if not proposals:
        st.caption(
            "No autoresearch proposals yet — operator-trigger an "
            "autoresearch cycle via the launcher to populate."
        )
        return
    st.caption(f"Last {len(proposals)} proposal(s), newest first")

    rows = [
        {
            "id": _short_id(p.improvement.id),
            "ts": (p.improvement.ts or "")[:19],
            "title": p.improvement.title,
            "role": _derive_role(p.improvement.files_touched),
            "score_delta_max": f"{_max_delta(p.benchmark_deltas):.4f}",
            "total_cycle_cost": _fmt_optional_float(p.total_cycle_cost),
            "outcome": _fmt_outcome(p.outcome),
        }
        for p in proposals
    ]
    # Browse-only dataframe + selectbox picker per
    # ``feedback_streamlit_dataframe_picker_pattern``. We do NOT use
    # ``on_select="rerun"``: under always-render layouts (this page
    # always renders both the table and the detail expander when a
    # selection is set), Streamlit 1.57's canvas-click event is
    # unreliable on keyless dataframes and ``StreamlitDuplicateElementKey``
    # raises when a ``key=`` is added under autorefresh.
    st.dataframe(
        rows,
        use_container_width=True,
        hide_index=True,
    )


def _render_detail(proposal: AutoresearchProposal) -> None:
    """Render the per-proposal detail panel.

    Three sub-sections: the Improvement markdown (rendered via
    ``st.markdown``), the benchmark_deltas / compare_results small
    dataframes (with empty-state captions when None), and the harness
    diff expander.
    """
    title = proposal.improvement.title
    short = _short_id(proposal.improvement.id)
    with st.expander(f"Proposal {short} — {title}", expanded=True):
        st.markdown("**Improvement record**")
        st.markdown(_render_improvement_markdown(proposal.improvement))

        st.markdown("**Benchmark deltas**")
        if proposal.benchmark_deltas:
            delta_rows = [
                {"role": role, "delta": delta} for role, delta in proposal.benchmark_deltas.items()
            ]
            st.dataframe(delta_rows, use_container_width=True, hide_index=True)
        else:
            st.caption("No benchmark_deltas on the lineage edge (gate hasn't stamped them).")

        st.markdown("**Compare results**")
        if proposal.compare_results:
            compare_rows = [
                {"seed": seed, "winner": winner}
                for seed, winner in proposal.compare_results.items()
            ]
            st.dataframe(compare_rows, use_container_width=True, hide_index=True)
        else:
            st.caption("No compare_results on the lineage edge.")

        _render_diff_section(proposal)


def _render_improvement_markdown(improvement: object) -> str:
    """Re-render the Improvement as a markdown block for the detail expander.

    Reconstructs from the in-memory dataclass rather than re-reading the
    file so the diff section + the markdown render share a single source
    of truth and the page works even if the underlying file is moved
    between the inventory walk and the detail render.
    """
    # Local import-free pull from the frozen dataclass fields.
    title = getattr(improvement, "title", "")
    rationale = getattr(improvement, "description", "")
    expected = getattr(improvement, "expected_impact", "")
    concrete = getattr(improvement, "concrete_change", "")
    files = getattr(improvement, "files_touched", [])
    principles = getattr(improvement, "principle_ids", [])
    parts: list[str] = [
        f"### {title}",
        "",
        "**Rationale**",
        "",
        str(rationale).strip() or "_(empty)_",
        "",
        "**Expected impact**",
        "",
        str(expected).strip() or "_(empty)_",
        "",
        "**Concrete change**",
        "",
        str(concrete).strip() or "_(empty)_",
        "",
        "**Files touched**",
        "",
    ]
    if files:
        parts.extend(f"- `{f}`" for f in files)
    else:
        parts.append("_(none)_")
    parts.extend(["", "**Principle IDs**", ""])
    if principles:
        parts.extend(f"- {p}" for p in principles)
    else:
        parts.append("_(none)_")
    return "\n".join(parts)


def _render_diff_section(proposal: AutoresearchProposal) -> None:
    """Render the harness diff expander; lazy git invocation."""
    st.markdown("**Harness diff**")
    parent = proposal.parent_version
    candidate = proposal.candidate_version
    if not parent or not candidate:
        st.caption(
            "No lineage edge yet — harness diff is unavailable until the "
            "Promotion Gate stamps parent + candidate versions."
        )
        return
    with st.expander(f"git diff harness/{parent} harness/{candidate}", expanded=False):
        diff_out, err = _run_git_diff(parent, candidate)
        if err is not None:
            st.warning(err)
            return
        if not diff_out.strip():
            st.caption("(no diff -- versions match byte-for-byte)")
            return
        st.code(diff_out, language="diff")


def _run_git_diff(parent: str, candidate: str) -> tuple[str, str | None]:
    """Shell out to ``git diff`` against the two harness version dirs.

    Returns ``(stdout, None)`` on success or ``("", error_message)`` on
    failure. The function NEVER raises -- the page must keep rendering
    even when git is missing, the repo root can't be resolved, or the
    diff itself errors. ``check=False`` is intentional: ``git diff``
    exits non-zero on diff-detected but we still want the stdout.
    """
    project_root = _resolve_project_root()
    if project_root is None:
        return "", "Could not resolve project root for git invocation."
    try:
        completed = subprocess.run(
            [
                "git",
                "-C",
                str(project_root),
                "diff",
                "--",
                f"harness/{parent}",
                f"harness/{candidate}",
            ],
            capture_output=True,
            text=True,
            check=False,
            encoding="utf-8",
        )
    except (FileNotFoundError, OSError) as exc:
        return "", f"git invocation failed: {exc}"
    if completed.returncode != 0 and not completed.stdout:
        stderr = completed.stderr.strip() or "git diff failed with no stderr."
        return "", f"git diff returned {completed.returncode}: {stderr}"
    return completed.stdout, None


def _resolve_project_root() -> Path | None:
    """Return the absolute path to the project root directory.

    Resolution order:

    1. ``VF_REPO_ROOT`` env var (consumed by :func:`harness_root` per
       loader.py) when set + existing on disk.
    2. Two parent dirs up from this file (``src/void_furnace_ui/pages/
       4_Autoresearch.py`` -> ``<repo>/`` after ``parents[3]``). Defensive
       fallback for local-dev / test runs.
    """
    import os

    override = os.environ.get("VF_REPO_ROOT")
    if override:
        root = Path(override)
        if root.is_dir():
            return root
    # Walk up: this file is at <repo>/src/void_furnace_ui/pages/4_Autoresearch.py
    here = Path(__file__).resolve()
    candidate = here.parents[3]
    if candidate.is_dir():
        return candidate
    return None


def _resolve_proposal_id(picked: str) -> str | None:
    """Parse the picker label back into an Improvement id short prefix.

    Picker label format: ``"<short_id> — <title>"``. Returns the short id
    portion or ``None`` if the label is the sentinel ``"(none)"`` or
    cannot be split.
    """
    if not picked or picked == "(none)":
        return None
    head = picked.split(" — ", maxsplit=1)[0].strip()
    return head or None


def main() -> None:
    config = Config.from_env()
    ledger = get_operator_ledger(config)

    render_pause_banner(ledger)
    render_deployed_version(config)

    st.title("Autoresearch")

    proposals = collect_proposals(harness_root())
    deferred = count_deferred(proposals)
    _render_banner(config, deferred)

    _render_proposals_table(proposals)

    if not proposals:
        return

    # Picker selectbox (reliable replacement for dataframe row-click).
    choices: list[str] = ["(none)"] + [
        f"{_short_id(p.improvement.id)} — {p.improvement.title}" for p in proposals
    ]
    picked = st.selectbox(
        "Open proposal detail:",
        options=choices,
        index=0,
        key="autoresearch_picker",
    )
    short_id = _resolve_proposal_id(picked)
    if short_id is None:
        return
    selected = next(
        (p for p in proposals if _short_id(p.improvement.id) == short_id),
        None,
    )
    if selected is None:
        return
    _render_detail(selected)


main()
