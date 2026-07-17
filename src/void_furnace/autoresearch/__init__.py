"""Autoresearch module (Phase N Step N0).

Holds the data structures + filesystem helpers for the autoresearch
loop: a Proposer surfaces candidate :class:`Improvement` records;
the Promotion Gate evaluates them; promoted ones get serialized to
``harness/improvements/<id>.md`` and referenced from the harness
lineage edge they spawn (see
:func:`void_furnace.harness.lineage.append_edge`'s
``improvement_record_path`` kwarg).

Public surface:

- :class:`Improvement` -- frozen dataclass capturing one proposed
  harness/governance change; JSON round-trip via :meth:`Improvement.to_json`
  / :meth:`Improvement.from_json` and filesystem round-trip via
  :meth:`Improvement.write_to` / :meth:`Improvement.read_from`.
"""

from __future__ import annotations

from void_furnace.autoresearch.improvement import Improvement
from void_furnace.autoresearch.promotion_gate import GateVerdict, gate_check

__all__ = ["GateVerdict", "Improvement", "gate_check"]
