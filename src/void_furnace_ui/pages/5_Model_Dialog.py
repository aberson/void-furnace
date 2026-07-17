"""Model Dialog page — turn-by-turn view of each role's model conversation.

Renders ``runs/<run_id>/transcripts/<role>.log`` (the agentic loop
transcript: model reasoning + tool call + tool result, per iteration)
broken up BY ROLE and BY TURN, so the operator can watch what each model
is actually doing instead of scrolling one giant log.

Layout:
  1. **Live now** — the role currently in flight (newest run with no
     ``ended_at``), rendered turn-by-turn, auto-refreshed every 5s.
  2. **Browse** — pick an issue, then Triage / Coder / Validator tabs;
     each tab shows that role's latest run (with an attempt picker when a
     role has multiple runs on the issue), turn-by-turn.
  3. **Full transcript** — raw log + download, per selected run.

Filesystem-driven (``runs/`` + ``harness/CURRENT``); NO ``gh`` calls, so
the 5s refresh is cheap and never touches the GitHub rate limit.

Honesty caveat surfaced in the UI: the agentic loop assembles its
transcript in memory and flushes it when the role finishes its turn-loop,
so a role's dialog appears all-at-once when that stage completes — not
token-by-token. The journal (``journalctl -fu void_furnace.service``) is
the true real-time feed; this page is the clean replay.
"""

from __future__ import annotations

from pathlib import Path

import streamlit as st
from streamlit_autorefresh import st_autorefresh  # type: ignore[import-untyped]

from void_furnace.config import Config
from void_furnace_ui._banner import render_pause_banner
from void_furnace_ui.services._ledger import get_operator_ledger
from void_furnace_ui.services.model_dialog import (
    ROLES,
    DialogTurn,
    ParsedDialog,
    RunRef,
    active_run,
    issues_with_runs,
    latest_run_per_role,
    parse_transcript,
    read_transcript,
    runs_for_issue,
    scan_runs,
    transcript_path,
)
from void_furnace_ui.services.model_provenance import build_provenance_rows

st_autorefresh(interval=5_000, key="model_dialog_refresh")

_ROLE_TITLES: dict[str, str] = {
    "triage": "Triage",
    "coder": "Coder",
    "validator": "Validator",
}


@st.cache_data(ttl=8, show_spinner=False)
def _scan_runs_cached(runs_dir_str: str) -> tuple[RunRef, ...]:
    """Cached run scan (ttl just under the 5s refresh cuts redundant reads)."""
    return scan_runs(Path(runs_dir_str))


@st.cache_data(ttl=600, show_spinner=False)
def _role_models() -> tuple[str, dict[str, str]]:
    """Return ``(harness_version, {role: "provider/model"})`` from the live harness.

    ``build_provenance_rows`` re-reads ``harness/CURRENT`` on each call;
    cached 10 min since a ``harness checkout`` is rare and the operator can
    hard-refresh. Never raises (the builder degrades to a fallback config).
    """
    version, rows = build_provenance_rows()
    by_role: dict[str, str] = {}
    for row in rows:
        if row.role and row.role not in ("—",) and row.provider not in ("—",):
            by_role.setdefault(row.role, f"{row.provider}/{row.model}")
    return version, by_role


def _run_caption(ref: RunRef) -> str:
    """One-line provenance for a run (role · iteration · timing · outcome)."""
    bits = [f"`{ref.run_id}`"]
    if ref.role:
        bits.append(f"**role:** `{ref.role}`")
    if ref.iteration_id is not None:
        bits.append(f"**iter:** {ref.iteration_id}")
    if ref.started_at:
        bits.append(f"**started:** `{ref.started_at}`")
    if ref.is_live:
        bits.append("🔴 **running**")
    elif ref.killed:
        bits.append("☠️ killed")
    elif ref.exit_code is not None:
        bits.append(f"exit `{ref.exit_code}`")
    return " · ".join(bits)


def _render_turn(turn: DialogTurn, *, expanded: bool) -> None:
    """Render one model turn as a collapsible block."""
    # Build a compact one-line summary for the expander header.
    if turn.model_content:
        head = turn.model_content.splitlines()[0]
    elif turn.exchanges:
        head = " · ".join(e.name for e in turn.exchanges)
    elif turn.notes:
        head = turn.notes[0]
    else:
        head = "(empty turn)"
    summary = head if len(head) <= 80 else head[:77] + "..."

    with st.expander(f"Turn {turn.index} — {summary}", expanded=expanded):
        if turn.model_content:
            st.markdown("**🧠 Model**")
            st.markdown(turn.model_content)
        for exch in turn.exchanges:
            label = f"**🔧 {exch.name}**"
            if exch.call_id:
                label += f"  ·  `{exch.call_id}`"
            st.markdown(label)
            if exch.args:
                st.code(exch.args, language="text")
            if exch.result:
                st.markdown("↳ result")
                st.code(exch.result, language="text")
        for note in turn.notes:
            st.caption(note)


def _render_dialog(parsed: ParsedDialog, *, live: bool) -> None:
    """Render a parsed transcript: turn blocks + full-transcript expander."""
    if not parsed.is_structured:
        # Non-agentic shape (claude JSON envelope, or crash pre-turn-1):
        # show the body raw so nothing is hidden.
        body = parsed.preamble or parsed.raw
        if body.strip():
            st.caption("(no turn structure detected — showing raw transcript)")
            st.code(body, language="text")
        else:
            st.info("Transcript file is empty — the role has not flushed its turns yet.")
        return

    last_idx = len(parsed.turns) - 1
    for i, turn in enumerate(parsed.turns):
        # Auto-expand the newest turn on the live panel so the operator
        # lands on the latest activity; collapse history.
        _render_turn(turn, expanded=(live and i == last_idx))

    if parsed.stderr.strip():
        with st.expander("⚠️ stderr", expanded=False):
            st.code(parsed.stderr, language="text")

    with st.expander("📄 Full raw transcript"):
        st.code(parsed.raw, language="text")
        st.download_button(
            "Download .log",
            data=parsed.raw,
            file_name="transcript.log",
            mime="text/plain",
            key=f"dl_{hash(parsed.raw) & 0xFFFFFFFF}",
        )


def _render_run(config: Config, ref: RunRef, role: str, *, live: bool) -> None:
    """Read + parse + render one run's transcript for a given role."""
    path = transcript_path(config.runs_dir, ref.run_id, role)
    raw = read_transcript(path)
    if raw is None:
        if live:
            st.info(
                f"`{role}` is running now — the transcript appears here when this "
                "stage finishes its turn-loop. For token-level live output, watch "
                "`journalctl -fu void_furnace.service`."
            )
        else:
            st.caption(f"(no `{role}` transcript at `{path}`)")
        return
    _render_dialog(parse_transcript(raw), live=live)


def _render_live(config: Config, runs: tuple[RunRef, ...]) -> None:
    st.subheader("🔴 Live now")
    ref = active_run(runs)
    if ref is None:
        st.success("Factory idle — no role is running right now. Browse history below.")
        return
    st.markdown(_run_caption(ref))
    role = ref.role or (ref.transcript_roles[0] if ref.transcript_roles else "coder")
    _render_run(config, ref, role, live=True)


def _render_browse(
    config: Config, runs: tuple[RunRef, ...], version: str, role_models: dict[str, str]
) -> None:
    st.subheader("Browse by issue + role")
    issues = issues_with_runs(runs)
    if not issues:
        st.caption("No runs recorded yet.")
        return

    issue = st.selectbox(
        "Issue",
        options=issues,
        format_func=lambda n: f"#{n}",
        key="model_dialog_issue",
    )
    issue_runs = runs_for_issue(runs, issue)
    by_role = latest_run_per_role(issue_runs)

    st.caption(f"Active harness: `{version}` · {len(issue_runs)} run(s) on #{issue}")

    tabs = st.tabs([_ROLE_TITLES.get(r, r.title()) for r in ROLES])
    for role, tab in zip(ROLES, tabs, strict=True):
        with tab:
            model = role_models.get(role)
            if model:
                st.caption(f"model: `{model}`")
            role_runs = tuple(r for r in issue_runs if r.role == role or role in r.transcript_roles)
            if not role_runs:
                st.caption(f"No `{role}` run for #{issue} yet.")
                continue
            # Attempt picker when a role ran more than once (retries).
            if len(role_runs) > 1:
                ref = st.selectbox(
                    f"{_ROLE_TITLES.get(role, role)} attempt",
                    options=role_runs,
                    format_func=lambda r: (
                        f"{r.started_at or r.run_id}" + (" · running" if r.is_live else "")
                    ),
                    key=f"model_dialog_attempt_{role}",
                )
            else:
                ref = by_role.get(role, role_runs[0])
            st.markdown(_run_caption(ref))
            _render_run(config, ref, role, live=ref.is_live)


def main() -> None:
    config = Config.from_env()
    ledger = get_operator_ledger(config)
    render_pause_banner(ledger)

    st.title("Model Dialog")
    st.caption(
        "The turn-by-turn conversation each role's model has with its tools — "
        "reasoning, tool calls, and results. Auto-refreshes every 5s."
    )

    runs = _scan_runs_cached(str(config.runs_dir))
    version, role_models = _role_models()

    _render_live(config, runs)
    st.divider()
    _render_browse(config, runs, version, role_models)


main()
