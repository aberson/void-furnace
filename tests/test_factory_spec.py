"""Guards for the factory-side spec home (``void_furnace.factory_spec``).

Phase FP Step 1 moved ``STEP_PROVENANCE`` + ``StepProvenance``, and Step 2 moved
the canonical state-machine DATA layer (``StateNode`` / ``StateEdge`` /
``StateGraph`` / ``build_state_graph`` / ``_bare`` / ``MERGED_STATE`` /
``UNKNOWN_STATE``), out of the UI module ``void_furnace_ui.services.state_graph``
into the factory package so the harness ``FactoryProfile`` assembler can own them
without the factory importing the UI. Two invariants protect those moves:

1. **Layering** -- ``factory_spec`` MUST NOT import ``void_furnace_ui`` (no
   factory -> UI dependency). Asserted by an AST scan so a *lazy* (function-body)
   import is caught too, not just top-level ones.
2. **Back-compat re-export** -- ``state_graph`` must re-export the SAME objects,
   so existing consumers importing from ``state_graph`` are byte-for-byte
   unaffected. Asserted with ``is`` (identity), not ``==``, so a future
   re-duplication (a second def/literal that merely compares equal) fails this
   test.
"""

from __future__ import annotations

import ast
from pathlib import Path


def _factory_spec_path() -> Path:
    """Resolve ``src/void_furnace/factory_spec.py`` relative to this test."""
    here = Path(__file__).resolve()
    # tests/test_factory_spec.py -> ascend once to <repo>/.
    repo = here.parent.parent
    return repo / "src" / "void_furnace" / "factory_spec.py"


def test_factory_spec_does_not_import_void_furnace_ui() -> None:
    """AST-scan factory_spec.py: it MUST NOT import ``void_furnace_ui``.

    Walks every import node (top-level AND nested in functions/classes) so a
    lazy import inside a function body is caught as well.
    """
    source = _factory_spec_path().read_text(encoding="utf-8")
    tree = ast.parse(source, filename=str(_factory_spec_path()))
    offenders: list[tuple[int, str]] = []

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name.split(".")[0] == "void_furnace_ui":
                    offenders.append((node.lineno, f"import {alias.name}"))
        elif isinstance(node, ast.ImportFrom):
            if (node.module or "").split(".")[0] == "void_furnace_ui":
                offenders.append((node.lineno, f"from {node.module} import ..."))

    assert offenders == [], (
        f"void_furnace.factory_spec must not import void_furnace_ui "
        f"(no factory->UI dependency); offenders: {offenders}"
    )


def test_state_graph_reexports_the_same_provenance_objects() -> None:
    """``state_graph`` must re-export the IDENTICAL provenance objects.

    Identity (``is``) not equality -- a future re-duplication (a second dict
    literal that merely ``==`` the original) must fail this test, per the
    workspace "one source of truth for data-shape constants" rule.
    """
    from void_furnace import factory_spec
    from void_furnace_ui.services import state_graph

    assert state_graph.STEP_PROVENANCE is factory_spec.STEP_PROVENANCE
    assert state_graph.StepProvenance is factory_spec.StepProvenance


def test_state_graph_reexports_the_same_state_machine_objects() -> None:
    """``state_graph`` must re-export the IDENTICAL state-machine data layer.

    Step 2 moved the graph data layer factory-side; ``state_graph`` re-exports it
    so UI consumers (``app``, ``flow_path``, ``test_state_graph``) keep importing
    from ``state_graph`` unchanged. Identity (``is``), per the workspace
    one-source-of-truth rule: a future re-duplication of e.g. ``StateGraph`` (a
    second class def UI-side that merely ``==`` the original) must turn this RED.
    """
    from void_furnace import factory_spec
    from void_furnace_ui.services import state_graph

    assert state_graph.StateNode is factory_spec.StateNode
    assert state_graph.StateEdge is factory_spec.StateEdge
    assert state_graph.StateGraph is factory_spec.StateGraph
    assert state_graph.build_state_graph is factory_spec.build_state_graph
    assert state_graph._bare is factory_spec._bare
    assert state_graph.MERGED_STATE is factory_spec.MERGED_STATE
    assert state_graph.UNKNOWN_STATE is factory_spec.UNKNOWN_STATE
