"""Join the static per-step provenance with the LIVE harness model config.

The Flow page's "Factory state machine" diagram shows the issue lifecycle
(nodes = states, edges = dispatched actions). This service answers the
adjacent transparency question -- *what model and code runs each step* --
by joining :data:`state_graph.STEP_PROVENANCE` (action -> role slot(s) +
``workflows/`` module, pure factory knowledge) with the model assignments
in the currently-checked-out harness
(:func:`void_furnace.harness.loader.current`).

``current()`` re-reads ``harness/CURRENT`` on EVERY call (per the harness
loader's D12 contract), so the table tracks a ``void_furnace harness
checkout`` without a UI restart and doubles as a "which harness is live"
indicator. It never raises for a missing/broken ``CURRENT`` -- it falls
back to a synthesized snapshot -- so a degraded harness surfaces the
fallback config here rather than crashing the page.

NO streamlit import (enforced by
``tests/test_void_furnace_ui/test_no_streamlit_in_services.py``): this is
a data builder, the rendering lives in ``app._render_model_provenance``.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Final

from void_furnace.harness import loader as harness_loader
from void_furnace_ui.services.state_graph import STEP_PROVENANCE

#: Placeholder shown in a column that has no value for a given row (e.g. the
#: role/provider of the mechanical ``auto-merge`` step).
NA: Final[str] = "—"

#: Model-column note for an action that runs no model at all (``auto-merge``
#: is a ``gh`` API merge -- mechanical, no LLM in the loop).
MECHANICAL_NOTE: Final[str] = "(mechanical — no model)"

#: Model-column note for an action whose candidate role slots exist but none
#: are present in the active harness config -- a real misconfiguration
#: surfaced rather than hidden (e.g. a ``validate`` step with neither the
#: unified ``validator`` nor the split ``validator_*`` slots assigned).
UNCONFIGURED_NOTE: Final[str] = "(no role in active config)"


@dataclass(frozen=True)
class ProvenanceRow:
    """One row of the per-step model/code table.

    A multi-model step (split-critic ``validate``) expands to one row per
    role, so ``step`` / ``code`` repeat across its rows.
    """

    step: str
    role: str
    provider: str
    model: str
    code: str


@dataclass(frozen=True)
class ProfileSummary:
    """The active factory profile's identity for the Flow-page caption.

    A UI projection of the assembled
    :class:`~void_furnace.harness.profile.FactoryProfile` -- just the fields the
    caption needs (name + provider class + judges-per-validate-step). Pure data,
    NO streamlit; ``app._render_profile_summary`` renders it.
    """

    version: str
    name: str | None
    provider_class: str
    judge_count: int


def build_profile_summary() -> ProfileSummary:
    """Assemble the active harness's :class:`ProfileSummary` (Phase FP Step 5).

    Sources the assembled ``FactoryProfile`` via
    :func:`void_furnace.harness.loader.current_profile`, which re-reads
    ``harness/CURRENT`` on every call -- so the caption tracks a ``harness
    checkout`` live, exactly like :func:`build_provenance_rows`. Never raises for
    a missing/broken ``CURRENT``: ``current()`` degrades to the fallback
    snapshot, whose profile carries ``name=None``.
    """
    profile = harness_loader.current_profile()
    return ProfileSummary(
        version=profile.version,
        name=profile.name,
        provider_class=profile.provider_class,
        judge_count=profile.judge_count,
    )


def build_provenance_rows() -> tuple[str, tuple[ProvenanceRow, ...]]:
    """Return ``(active_harness_version, rows)`` for the per-step table.

    Iterates :data:`STEP_PROVENANCE` in declared (lifecycle) order, looking
    each action's candidate role slots up in the live harness's
    ``models.toml``. An action with a present role emits one
    :class:`ProvenanceRow` per present role (so split-critic ``validate``
    shows both its primary + adversarial models). An action with no role in
    the loaded config emits a single placeholder row -- :data:`MECHANICAL_NOTE`
    when the action defines no candidate roles (``auto-merge``), else
    :data:`UNCONFIGURED_NOTE` (a genuine config gap, surfaced).
    """
    snapshot = harness_loader.current()
    models = snapshot.models

    rows: list[ProvenanceRow] = []
    for action, prov in STEP_PROVENANCE.items():
        present_roles = [role for role in prov.candidate_roles if role in models]
        if not present_roles:
            note = MECHANICAL_NOTE if not prov.candidate_roles else UNCONFIGURED_NOTE
            rows.append(
                ProvenanceRow(
                    step=action,
                    role=NA,
                    provider=NA,
                    model=note,
                    code=prov.code_module,
                )
            )
            continue
        for role in present_roles:
            assignment = models[role]
            rows.append(
                ProvenanceRow(
                    step=action,
                    role=role,
                    provider=assignment.provider,
                    model=assignment.model_id,
                    code=prov.code_module,
                )
            )

    return snapshot.version, tuple(rows)
