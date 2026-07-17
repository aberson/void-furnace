"""Silent-wiring guard for the ``label_transitions`` feature.

Every ``gh.add_label`` / ``gh.remove_label`` callsite in factory code
must be paired with a ``state.record_label_transition`` call in the
same function body. Without the pair, the SQLite ``label_transitions``
table silently drifts away from GitHub's label truth -- and the UI's
"time in current state" + stuck-status chip degrades to unhelpful
defaults without anyone noticing until the operator stares at a stale
chip and wonders why.

Per ``dev/.claude/rules/code-quality.md`` § "New components require
an integration test through the production caller". This is the
silent-wiring guard for label_transitions: each gh op in factory code
must have a recorded transition row.

Walks every ``.py`` under ``src/void_furnace/`` (excluding modules
that are not factory callsites for label state -- ``state.py`` itself
plus pure-data modules), parses each module with ``ast``, traces each
FunctionDef, and asserts:

  function has gh.add_label/remove_label call
  =>
  function has state.record_label_transition call

The reverse direction (record call without a paired gh op) is allowed:
the orchestrator may legitimately record a transition without owning
the gh op when threading state through helpers.
"""

from __future__ import annotations

import ast
from pathlib import Path

# Object names that resolve to the ``github`` module at call sites
# inside factory workflows. Tests in this codebase routinely use
# ``gh_mod`` / ``gh_module`` / ``gh`` interchangeably as the parameter
# name for the injected dependency. The AST guard must recognize all
# three to avoid false negatives.
_GH_NAMES: frozenset[str] = frozenset({"gh", "gh_mod", "gh_module"})

# Same idea for state references at call sites: triage uses ``state``,
# coder's ``_on_failure`` uses ``state_mod``, recovery uses ``state``.
_STATE_NAMES: frozenset[str] = frozenset({"state", "state_mod", "state_module"})

# Modules under src/void_furnace/ whose .py files are NOT label-op call
# sites: pure data modules and the State class itself. The guard does
# not require these to record transitions.
_EXEMPT_REL_PATHS: frozenset[str] = frozenset(
    {
        "state.py",  # owns the recording method
        "labels.py",  # data-only
        "holdout.py",  # critic-holdout boundary; never touches gh
        "policy.py",  # constants only
        "types.py",  # dataclasses only
        "github.py",  # the gh module itself wraps these calls
    }
)


def _is_attr_call(call: ast.Call, *, obj_names: frozenset[str], attrs: frozenset[str]) -> bool:
    """Return True iff ``call`` is ``<obj_names>.<attrs>(...)``."""
    func = call.func
    if not isinstance(func, ast.Attribute):
        return False
    if func.attr not in attrs:
        return False
    value = func.value
    if not isinstance(value, ast.Name):
        return False
    return value.id in obj_names


def _function_calls(fn: ast.FunctionDef | ast.AsyncFunctionDef) -> list[ast.Call]:
    """Return every ``ast.Call`` node in ``fn``'s body, EXCLUDING calls
    nested inside another FunctionDef/AsyncFunctionDef (so a helper
    defined inline gets its own per-function pairing scope).
    """
    calls: list[ast.Call] = []

    class _Visitor(ast.NodeVisitor):
        def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
            if node is fn:
                self.generic_visit(node)
            # Else: skip — the nested function gets its own pairing scope.

        def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> None:
            if node is fn:
                self.generic_visit(node)

        def visit_Call(self, node: ast.Call) -> None:
            calls.append(node)
            self.generic_visit(node)

    _Visitor().visit(fn)
    return calls


def _src_dir() -> Path:
    return Path(__file__).resolve().parent.parent / "src" / "void_furnace"


def test_every_gh_label_op_has_paired_record_transition() -> None:
    """Every function with a gh.add_label/remove_label call must also
    call state.record_label_transition in the same function body.

    Pairing is enforced at function granularity (not module): a helper
    that only does the gh op without recording is a defect even if the
    caller records elsewhere -- the recorded transition would attribute
    to the wrong run_id / role.
    """
    src = _src_dir()
    assert src.is_dir(), f"src dir not found: {src}"

    offenders: list[tuple[str, str, int]] = []
    label_attrs = frozenset({"add_label", "remove_label"})
    record_attrs = frozenset({"record_label_transition"})

    for py_file in src.rglob("*.py"):
        rel = py_file.relative_to(src).as_posix()
        if rel in _EXEMPT_REL_PATHS:
            continue
        try:
            tree = ast.parse(py_file.read_text(encoding="utf-8"))
        except SyntaxError:  # pragma: no cover -- defensive
            continue

        for node in ast.walk(tree):
            if not isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
                continue
            calls = _function_calls(node)
            has_label_op = any(
                _is_attr_call(c, obj_names=_GH_NAMES, attrs=label_attrs) for c in calls
            )
            if not has_label_op:
                continue
            has_record = any(
                _is_attr_call(c, obj_names=_STATE_NAMES, attrs=record_attrs) for c in calls
            )
            if not has_record:
                offenders.append((rel, node.name, node.lineno))

    assert not offenders, (
        "Found functions with gh.add_label/remove_label calls but NO "
        "paired state.record_label_transition call. Either record the "
        "transition or thread `state` through and add the pair:\n  "
        + "\n  ".join(f"{f}:{ln}  {name}()" for f, name, ln in offenders)
    )


def test_record_label_transition_label_args_use_labels_module() -> None:
    """MEDIUM-2 regression guard (iter-2 review).

    Every ``state.record_label_transition`` call site MUST pass the
    ``label=`` kwarg as ``labels.X`` (an ``ast.Attribute`` resolving
    to the canonical constants in ``src/void_furnace/labels.py``), not
    as a bare string literal.

    Why: a string-literal ``label="factory:needs-fix"`` is one typo
    away from drifting from the `labels.NEEDS_FIX` constant. The
    parity guard in `test_labels.py` already locks the constants
    themselves down as the only producers of ``factory:`` strings in
    src/void_furnace/; this guard locks the consumer side of
    `record_label_transition` so a future edit can't sneak a literal
    past review.

    Scope: only the `record_label_transition` call's `label=` kwarg
    (or 3rd positional, but a grep of the codebase confirms all 29
    call sites use the kwarg form; this guard fails LOUDLY if a
    future call uses the positional form).
    """
    src = _src_dir()
    assert src.is_dir(), f"src dir not found: {src}"

    offenders: list[str] = []

    for py_file in src.rglob("*.py"):
        rel = py_file.relative_to(src).as_posix()
        if rel in _EXEMPT_REL_PATHS:
            continue
        try:
            tree = ast.parse(py_file.read_text(encoding="utf-8"))
        except SyntaxError:  # pragma: no cover -- defensive
            continue

        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            func = node.func
            if not isinstance(func, ast.Attribute):
                continue
            if func.attr != "record_label_transition":
                continue
            value = func.value
            if not isinstance(value, ast.Name) or value.id not in _STATE_NAMES:
                continue

            # Look for the `label=` kwarg.
            label_kw: ast.keyword | None = None
            for kw in node.keywords:
                if kw.arg == "label":
                    label_kw = kw
                    break

            if label_kw is None:
                # 3rd positional? record_label_transition signature is
                # (issue_number, *, op, label, role, run_id) -- only the
                # first arg is positional, so any other positional is a
                # programmer error a unit test would catch. But if a
                # future refactor adds a positional form, flag it.
                offenders.append(
                    f"{rel}:{node.lineno}  record_label_transition call has no "
                    f"label= kwarg; positional form is not allowed (signature "
                    f"has keyword-only `label`)"
                )
                continue

            kw_value = label_kw.value
            # The narrow fail: a bare string literal like
            # `label="factory:needs-fix"`. The reviewer's stated
            # concern is precisely the "hardcoded
            # 'factory:needs-fix' instead of labels.NEEDS_FIX" case.
            # Other forms are legitimate:
            #   - `label=labels.X` (ast.Attribute on labels module)
            #     -- the canonical form
            #   - `label=destination` (ast.Name) -- triage/validator
            #     dispatch a destination local that was itself
            #     assigned from labels.X in an earlier branch; the
            #     dispatch is the whole point of those helpers
            #   - `label=label_map[outcome]` etc. (ast.Subscript) --
            #     same dispatch idea, indexed table form
            # Banning the dispatch forms would force the helpers to
            # be rewritten with N redundant record calls. We only
            # ban the string-literal form, which is the actual hazard.
            if isinstance(kw_value, ast.Constant) and isinstance(kw_value.value, str):
                offenders.append(
                    f"{rel}:{node.lineno}  record_label_transition uses string "
                    f"literal {kw_value.value!r} for label; use the corresponding "
                    f"labels.X constant from src/void_furnace/labels.py instead"
                )

    assert not offenders, (
        "Found record_label_transition call(s) whose label= kwarg is a "
        "bare string literal. This drifts the recorded row from the "
        "canonical label vocabulary in src/void_furnace/labels.py and "
        "risks silent label-string typos. Use a `labels.X` constant "
        "(or a local that was assigned from `labels.X`) instead.\n  " + "\n  ".join(offenders)
    )
