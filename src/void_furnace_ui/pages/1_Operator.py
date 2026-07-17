"""Operator page -- Retro launchpad.

Renders the Retro launchpad directly (no tabs). Issues are filed via the
operator-launcher's ``submit-issue-target`` catalog entry on ``:8503``.

NO autorefresh -- retros and merged-PR sets change rarely enough that
the F5-when-curious cadence is fine. The AST guard in
``tests/test_void_furnace_ui/test_pages_lockdown.py`` enforces
no-autorefresh statically.
"""

from __future__ import annotations

import streamlit as st

from void_furnace.config import Config
from void_furnace_ui._banner import render_deployed_version, render_pause_banner
from void_furnace_ui.services._gh import GhRunner
from void_furnace_ui.services._ledger import get_operator_ledger
from void_furnace_ui.services.iterations_view import IterationRow, list_iterations
from void_furnace_ui.services.retro_inventory import (
    MergedPR,
    Retro,
    find_ripe_for_retro,
    list_retros,
    retro_in_iteration_window,
)

# `st.set_page_config` is called once in `app.py` (entry script); calling
# it again here under the `st.navigation()` layout raises
# StreamlitSetPageConfigMustBeFirstCommandError on the second render.
# Page title / icon come from the `st.Page(..., title=..., icon=...)`
# registration in `app.py`.

# Sentinel value used by the Retro iteration filter selectbox to mean
# "no filter applied".
_FILTER_ALL = "all"


def _format_iteration_choice(iteration: IterationRow) -> str:
    """Human-readable label for the iteration filter selectbox."""
    when = (iteration.started_at or "")[:10]
    end = (iteration.ended_at or "open")[:10]
    return f"#{iteration.iteration_id} · {when}→{end}"


def _render_retro_tab(config: Config, gh_runner: GhRunner) -> None:
    """Retro launchpad — ripe PRs + past retros, with iteration filter."""
    retros_dir = config.repo_root / "documentation" / "retrospectives"
    retros = list_retros(retros_dir)

    merged_prs_raw = gh_runner.list_merged_prs(config.target_repo)
    merged_prs = tuple(
        MergedPR(
            number=pr.number,
            title=pr.title,
            merged_at=pr.merged_at,
            url=pr.url,
        )
        for pr in merged_prs_raw
    )
    merged_prs_by_number: dict[int, MergedPR] = {pr.number: pr for pr in merged_prs}

    ripe = find_ripe_for_retro(merged_prs, retros)

    iterations = list_iterations(config.db_path)
    choices: list[str] = [_FILTER_ALL] + [_format_iteration_choice(it) for it in iterations]
    by_label: dict[str, IterationRow | None] = {_FILTER_ALL: None}
    for it in iterations:
        by_label[_format_iteration_choice(it)] = it

    prior = st.session_state.get("retro_iteration_filter", _FILTER_ALL)
    if prior not in choices:
        prior = _FILTER_ALL
    selected_label = st.selectbox(
        "Iteration filter",
        options=choices,
        index=choices.index(prior),
        help=(
            "Filter Past retros to retros whose cited PRs merged within the "
            "selected iteration's window. 'all' disables the filter."
        ),
        key="retro_iteration_filter",
    )
    selected_iteration = by_label.get(selected_label)

    st.subheader(f"Ripe for retro ({len(ripe)})")
    if not ripe:
        st.info("No merged PRs are missing a retrospective.")
    else:
        # L3 shipped a `retro-start` operator-launcher catalog entry
        # that supersedes the prior per-PR `st.code(launch_cmd)` block.
        # Operator now launches retros via the launcher (one search +
        # click) instead of copy-pasting a `claude` command per row.
        for pr in ripe:
            with st.container(border=True):
                st.markdown(
                    f"**[#{pr.number}]({pr.url})** — {pr.title}  \nmerged_at: `{pr.merged_at}`"
                )

    st.markdown("---")
    if selected_iteration is None:
        filtered_retros: tuple[Retro, ...] = retros
        st.subheader(f"Past retros ({len(filtered_retros)})")
    else:
        filtered_retros = tuple(
            r
            for r in retros
            if retro_in_iteration_window(
                r,
                selected_iteration.started_at,
                selected_iteration.ended_at,
                merged_prs_by_number,
            )
        )
        st.subheader(
            f"Past retros — iteration #{selected_iteration.iteration_id} "
            f"({len(filtered_retros)} / {len(retros)})"
        )
    if not filtered_retros:
        if selected_iteration is None:
            st.caption(f"(no retros found under `{retros_dir}`)")
        else:
            st.caption("(no retros whose cited PRs merged in this iteration's window)")
    else:
        for retro in filtered_retros:
            with st.expander(f"{retro.date} — {retro.target}"):
                try:
                    body = retro.path.read_text(encoding="utf-8")
                except OSError as exc:
                    st.error(f"Failed to read {retro.path}: {exc}")
                    continue
                st.markdown(body)


def main() -> None:
    config = Config.from_env()
    gh_runner = GhRunner()
    ledger = get_operator_ledger(config)

    render_pause_banner(ledger)
    render_deployed_version(config)

    st.title("Operator")

    _render_retro_tab(config, gh_runner)


main()
