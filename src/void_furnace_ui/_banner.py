"""App-wide pause banner shared by ``app.py`` + every page module.

Streamlit's multipage router only invokes ``app.py``'s top-level
``main()`` on the landing page; the sidebar nav routes to ``pages/*.py``
which each call their own ``main()``. To make the pause banner visible
on every page (per plan §10 testing strategy step 2 -- "banner appears
on Health AND on Flow AND on Iterations AND on Submit AND on Retro"),
each page imports :func:`render_pause_banner` and calls it at the top
of its render path.

The banner reads two sources:

* :func:`operator_actions.is_factory_paused` -- the truth boolean
  (``systemctl is-active void_furnace.timer``).
* :class:`OperatorOverridesLedger` -- the "why" (operator's reason +
  timestamp on the most-recent pause / resume row).

Plan §D6 contract: systemctl is the source of truth for the boolean;
the JSONL is for the human-readable reason. When the two disagree the
banner renders a warning instead of either of the normal states.
"""

from __future__ import annotations

import streamlit as st

from void_furnace.autoresearch import cost_attribution, lock
from void_furnace.config import Config
from void_furnace.harness.loader import harness_root
from void_furnace.operator_overrides import OperatorOverridesLedger
from void_furnace.state import State
from void_furnace_ui.services import operator_actions
from void_furnace_ui.services.autoresearch_inventory import (
    collect_proposals,
    count_deferred,
)
from void_furnace_ui.services.deployed_version import deployed_version


def render_pause_banner(ledger: OperatorOverridesLedger) -> None:
    """Render the app-wide pause banner if the factory is paused (or mismatched).

    Three rendered shapes:

    1. **Paused, JSONL pause row present**: ``st.error`` with operator,
       timestamp, and reason from the most-recent ``record_pause`` row.
    2. **Paused, no JSONL pause row**: ``st.error`` noting "paused via
       CLI" -- the operator paused outside the UI (e.g. direct
       ``systemctl disable``) so we have no reason to surface.
    3. **Not paused, but JSONL says paused** (latest_pause > latest_resume):
       ``st.warning`` mismatch message. This is the D6 state-mismatch
       case (operator paused via UI, then re-enabled via shell).

    When ``is_factory_paused()`` returns ``False`` AND the JSONL agrees
    (or is empty), this function renders nothing -- callers can safely
    call it unconditionally at the top of every page.
    """
    paused = operator_actions.is_factory_paused()
    latest_pause = ledger.latest_pause()
    latest_resume = ledger.latest_resume()

    if paused:
        if latest_pause is None or (
            latest_resume is not None and latest_resume.ts > latest_pause.ts
        ):
            # systemctl says paused but the JSONL either has no pause
            # row or the latest pause was already followed by a resume
            # (paused-via-CLI case). Surface the boolean truth but flag
            # the missing context.
            st.error(
                "⏸️ **Factory paused** (no JSONL record found — paused "
                "via CLI). Resume via the Health page."
            )
        else:
            st.error(
                f"⏸️ **Factory paused** by `{latest_pause.operator}` at "
                f"{latest_pause.ts}. Reason: {latest_pause.reason}"
            )
        return

    # Not paused per systemctl. Check JSONL for mismatch.
    if latest_pause is not None and (latest_resume is None or latest_pause.ts > latest_resume.ts):
        # JSONL says paused (no later resume) but systemctl says active.
        # D6 mismatch case: operator paused via UI then ran `systemctl
        # enable` directly from a shell, or the substrate restarted and
        # re-enabled the timer.
        st.warning(
            "⚠️ Pause state mismatch — JSONL says paused but systemctl "
            f"says active. Last pause: {latest_pause.reason} "
            f"({latest_pause.ts})"
        )


def render_autoresearch_status(config: Config) -> None:
    """Render a one-line autoresearch status indicator.

    Format: ``**Autoresearch:** <STATE> — <N> deferred — $<X> today``

    States: ``PAUSED`` (lock holder == ``operator-paused``),
    ``RUNNING`` (lock holder == ``autoresearch`` — cycle in progress),
    ``ACTIVE`` (lock unheld). Surfacing a ``RUNNING`` state gives the
    operator immediate feedback during the multi-minute propose→gate
    cycle without leaving the current page.

    Defensive: a missing autoresearch_lock table (pre-Phase-N substrate)
    or a closed-DB error degrades to ``ACTIVE`` + $0.00 spend rather
    than crashing the page.
    """
    holder: str | None
    spent: float
    try:
        with State(config.db_path) as state:
            holder = lock.is_held(state)
            spent = cost_attribution.daily_spent(state, config.cost_ledger_path)
    except Exception:  # noqa: BLE001 -- defensive on substrate IO
        holder = None
        spent = 0.0
    if holder == "operator-paused":
        state_label = "⏸ PAUSED"
    elif holder == "autoresearch":
        state_label = "🔄 RUNNING"
    else:
        state_label = "● ACTIVE"
    try:
        proposals = collect_proposals(harness_root())
        deferred = count_deferred(proposals)
    except Exception:  # noqa: BLE001 -- defensive on harness IO
        deferred = 0
    st.markdown(f"**Autoresearch:** {state_label} — {deferred} deferred — ${spent:.2f} today")


# Roles to show first in the Models banner line, in display order.
# Remaining roles (e.g. "replay") are appended sorted.
_BANNER_KEY_ROLES: tuple[str, ...] = (
    "coder",
    "triage",
    "validator_primary",
    "validator_adversarial",
    "retro",
)


def render_deployed_version(config: Config) -> None:
    """Render deployed-code + active-harness + model + runtime param lines.

    Line 1 (always): ``Deployed: <short-sha> · harness: <version>``
    Line 2 (when harness models available): per-role ``provider:model_id``
    Line 3 (when llama-server reachable): live runtime params; falls back
      to lifecycle mode only when the server is unreachable but the
      topology was loaded.

    Fully defensive: each line renders independently; a failure in one
    sub-resolver does not suppress the others. When llama-server is down
    the banner degrades gracefully to harness-only info (per plan Step 14
    "falls back to harness config only" requirement).
    """

    dv = deployed_version(config.repo_root)
    sha = dv.factory_sha or "unknown"
    st.caption(f"Deployed: `{sha}` · harness: `{dv.harness_version}`")

    if dv.active_models:
        parts: list[str] = []
        for role in _BANNER_KEY_ROLES:
            if role in dv.active_models:
                parts.append(f"{role}: `{dv.active_models[role]}`")
        for role in sorted(dv.active_models):
            if role not in _BANNER_KEY_ROLES:
                parts.append(f"{role}: `{dv.active_models[role]}`")
        st.caption("Models: " + " · ".join(parts))

    ri = dv.runtime_info
    if ri is not None:
        if ri.server_up:
            rt_parts: list[str] = [f"mode: `{ri.lifecycle_mode}`"]
            if ri.resident_model:
                rt_parts.append(f"resident: `{ri.resident_model}`")
            if ri.ctx_size is not None:
                rt_parts.append(f"ctx: {ri.ctx_size:,}")
            if ri.batch_size is not None:
                rt_parts.append(f"batch: {ri.batch_size}")
            if ri.n_cpu_moe is not None:
                rt_parts.append(f"n_cpu_moe: {ri.n_cpu_moe}")
            if ri.kv_cache_type is not None:
                rt_parts.append(f"kv: `{ri.kv_cache_type}`")
            st.caption("Runtime: " + " · ".join(rt_parts))
        else:
            st.caption(f"Runtime: `{ri.lifecycle_mode}` mode · llama-server: not reachable")
