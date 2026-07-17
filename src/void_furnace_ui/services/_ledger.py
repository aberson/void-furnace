"""Factory function for the Phase B :class:`OperatorOverridesLedger`.

The ledger's on-disk path is fixed by the plan §6 spec at
``<state_dir>/operator_overrides.jsonl``. This module exposes a
``get_operator_ledger(config)`` helper so UI surfaces (Flow detail
expander, Health pause/resume card, app-wide banner) don't each have
to repeat the path-composition boilerplate.

Lives under ``services/`` (no streamlit import) so the banner helper
that DOES touch streamlit (``void_furnace_ui._banner``) can call it
without violating the ``test_no_streamlit_in_services`` AST guard.
"""

from __future__ import annotations

from void_furnace.config import Config
from void_furnace.operator_overrides import OperatorOverridesLedger


def get_operator_ledger(config: Config) -> OperatorOverridesLedger:
    """Return the canonical ledger instance.

    Path is ``config.state_dir / "operator_overrides.jsonl"``. The
    ledger's ``__init__`` creates the parent dir if missing (mirrors
    :class:`CostLedger`), so a fresh substrate with no state_dir yet
    is handled transparently.
    """
    return OperatorOverridesLedger(config.state_dir / "operator_overrides.jsonl")
