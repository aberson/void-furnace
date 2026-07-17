"""Cost-ledger source split (Phase M-late ML2 #121).

The Health page's cost section needs to split ``cost_ledger.jsonl``
spend into "production iteration ticks" vs "benchmark + compare
invocations" per plan §6 D5. The discriminator is the row's
``iteration_id`` field:

  - Non-null integer (and not bool — ``isinstance(True, int)`` is
    True in Python) -> production.
  - None / missing / non-int -> benchmark/compare.

Today benchmark spend is NOT in ``cost_ledger.jsonl`` -- #126 is the
follow-up that wires it in. The widget still renders the shape so
operators see the per-source view before #126 lands; the benchmark
column degrades to ``$0.0000`` until then.

NOTE: this module MUST NOT import streamlit -- enforced by
``tests/test_void_furnace_ui/test_no_streamlit_in_services.py``.
"""

from __future__ import annotations

import json
from pathlib import Path


def cost_split_by_source(ledger_path: Path) -> tuple[float, float]:
    """Return ``(production_usd, benchmark_usd)`` summed from the ledger.

    Args:
        ledger_path: Absolute path to ``cost_ledger.jsonl``.

    Returns:
        Tuple of ``(production_total, benchmark_total)``. Both are
        ``0.0`` when the ledger file is absent / unreadable / empty.
        Malformed rows (non-JSON, non-dict, non-numeric usd_signal)
        are skipped silently — never crash on operator substrate.
    """
    if not ledger_path.exists():
        return (0.0, 0.0)
    try:
        raw = ledger_path.read_text(encoding="utf-8")
    except OSError:
        return (0.0, 0.0)

    production_total = 0.0
    benchmark_total = 0.0
    for line in raw.splitlines():
        if not line.strip():
            continue
        try:
            row = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(row, dict):
            continue
        signal = row.get("usd_signal")
        # Reject bools (which are ints in Python) and non-numeric values.
        if not isinstance(signal, int | float) or isinstance(signal, bool):
            continue
        row_iter = row.get("iteration_id")
        # ``isinstance(True, int)`` is True -- reject bools explicitly so
        # ``iteration_id=True`` doesn't sweep into the production bucket.
        is_production = isinstance(row_iter, int) and not isinstance(row_iter, bool)
        if is_production:
            production_total += float(signal)
        else:
            benchmark_total += float(signal)
    return (production_total, benchmark_total)
