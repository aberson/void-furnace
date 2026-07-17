"""Tests for ``void_furnace.labels``.

Single source of truth for the ``factory:*`` GitHub label vocabulary
(see ``.claude/rules/code-quality.md`` § "One source of truth for
data-shape constants"). The load-bearing test is the AST source-scan
below: re-introducing any ``"factory:..."`` string literal in a source
file other than ``labels.py`` fails the test.

Mirrors the AST-source-scan pattern from Phase 1.6 P2's
``tests/test_policy.py`` (PR_SIZE_CAP_LINES dedup).
"""

from __future__ import annotations

import ast
from pathlib import Path

from void_furnace import labels


def test_all_labels_count_and_prefix() -> None:
    """Exactly 10 unique labels, each ``factory:``-prefixed.

    The 10th label (``factory:refining``) landed in Phase RG Step 3 for the
    readiness-gate intake stage.
    """
    assert len(labels.ALL_LABELS) == 10
    assert len(set(labels.ALL_LABELS)) == 10
    for lbl in labels.ALL_LABELS:
        assert lbl.startswith("factory:"), lbl


def test_every_label_group_has_at_least_one_label() -> None:
    """No orphan ``LabelGroup`` -- every group is used by at least one label,
    except ``UNLABELED`` which represents the no-label state by design and
    intentionally has no LABEL_TO_GROUP mapping (no factory:* label can map
    to "absence of a factory:* label").
    """
    used_groups = set(labels.LABEL_TO_GROUP.values())
    for group in labels.LabelGroup:
        if group is labels.LabelGroup.UNLABELED:
            continue
        assert group in used_groups, f"LabelGroup.{group.name} is orphan"


def test_label_to_group_parity() -> None:
    """``ALL_LABELS`` and ``LABEL_TO_GROUP`` cover exactly the same keys.

    Catches the failure mode where a future PR extends ``ALL_LABELS``
    but forgets to add the same label to ``LABEL_TO_GROUP`` -- the UI
    would silently mis-classify (KeyError or default bucket) on the
    Flow page.
    """
    assert set(labels.ALL_LABELS) == set(labels.LABEL_TO_GROUP.keys())


def _module_docstring_node(tree: ast.Module) -> ast.Constant | None:
    """Return the module's docstring AST node, or None if there is none."""
    if not tree.body:
        return None
    first = tree.body[0]
    if isinstance(first, ast.Expr) and isinstance(first.value, ast.Constant):
        if isinstance(first.value.value, str):
            return first.value
    return None


def _collect_docstring_nodes(tree: ast.Module) -> set[int]:
    """Return ``id()`` of every docstring constant under module / class / def.

    A docstring is the first statement of a Module/ClassDef/FunctionDef/
    AsyncFunctionDef body when that statement is an ``ast.Expr`` wrapping
    an ``ast.Constant`` string. We collect them so the source-scan can
    skip docstrings (which legitimately mention ``factory:*`` labels in
    prose) while still catching real string-literal usages.
    """
    skip: set[int] = set()
    mod_doc = _module_docstring_node(tree)
    if mod_doc is not None:
        skip.add(id(mod_doc))
    for node in ast.walk(tree):
        if isinstance(node, ast.ClassDef | ast.FunctionDef | ast.AsyncFunctionDef):
            if node.body:
                first = node.body[0]
                if isinstance(first, ast.Expr) and isinstance(first.value, ast.Constant):
                    if isinstance(first.value.value, str):
                        skip.add(id(first.value))
    return skip


def test_ast_regression_no_factory_literal_outside_labels_module() -> None:
    """No ``factory:*`` string literal may appear in ``src/void_furnace/``
    outside ``labels.py``.

    Walks every ``.py`` file under ``src/void_furnace/`` via ``ast``,
    collects every ``ast.Constant`` whose ``.value`` is a ``str`` that
    starts with ``"factory:"``, and asserts the only file producing such
    constants is ``labels.py`` itself. Docstrings (module / class / def)
    are skipped because they legitimately mention label names in prose.
    """
    src_dir = Path(__file__).resolve().parent.parent / "src" / "void_furnace"
    assert src_dir.is_dir(), f"src dir not found: {src_dir}"
    offenders: list[tuple[str, int, str]] = []
    for py_file in src_dir.rglob("*.py"):
        if py_file.name == "labels.py":
            continue
        tree = ast.parse(py_file.read_text(encoding="utf-8"))
        docstring_ids = _collect_docstring_nodes(tree)
        for node in ast.walk(tree):
            if not isinstance(node, ast.Constant):
                continue
            if id(node) in docstring_ids:
                continue
            value = node.value
            if isinstance(value, str) and value.startswith("factory:"):
                rel = py_file.relative_to(src_dir.parent.parent)
                offenders.append((str(rel), node.lineno, value))
    assert not offenders, (
        "Found `factory:` string literals outside labels.py -- these must "
        "import from `void_furnace.labels` instead:\n  "
        + "\n  ".join(f"{f}:{ln}  -> {value!r}" for f, ln, value in offenders)
    )
