"""V2 Phase A Step 5: post-merge per-HI compliance analyzer + KDD-2 guardrail.

Two distinct test surfaces in one file:

1. ``test_analyzer_does_not_touch_critic_path`` -- LOAD-BEARING AST-walk
   guardrail per plan §6 D4. Walks the ``analyze_iteration`` function
   body and asserts no reference to ``holdout``, ``build_critic_prompt``,
   ``critic``, or ``prompts/critic.md`` path strings ever lands inside
   the analyzer. If a future commit re-introduces a holdout-path read
   while extending the analyzer, this test FAILS.

2. ``test_parse_*`` / ``test_analyze_*`` -- per-HI verdict logic.
   PASS / FAIL / N/A cases including the HI-5 retro replay.

The PR-shape contract :func:`analyze_iteration` consumes is
``{number, title, body, diff_files, diff_content}``; tests plant that
shape directly.
"""

from __future__ import annotations

import ast
import inspect
from typing import Any

from void_furnace.mission_artifacts import analyze_iteration

# ---------------------------------------------------------------------
# KDD-2 AST-walk guardrail (LOAD-BEARING)
# ---------------------------------------------------------------------

# Identifier substrings the analyzer must never reference. ``critic``
# matches both bare-identifier and attribute access (e.g.
# ``holdout.build_critic_prompt``); ``holdout`` matches the module name.
# ``build_critic_prompt`` is the specific public function the holdout
# module exposes -- included explicitly so a deliberate rename of the
# module to e.g. ``crit_io`` doesn't slip past the substring check.
_FORBIDDEN_IDENTIFIER_SUBSTRINGS: tuple[str, ...] = (
    "holdout",
    "build_critic_prompt",
    "critic",
)

# String-literal substrings the analyzer must never embed in source.
# Targeting the critic prompt template's filesystem path explicitly --
# a future analyzer that "just reads MISSION.md and oh also the critic
# prompt" would land this string.
_FORBIDDEN_PATH_SUBSTRINGS: tuple[str, ...] = (
    "prompts/critic.md",
    "prompts\\critic.md",  # Windows path separator -- belt-and-suspenders
)


def _collect_docstring_node_ids(tree: ast.AST) -> set[int]:
    """Return id() values of string Constant nodes that are docstrings.

    A docstring is the first statement of a Module / FunctionDef /
    AsyncFunctionDef / ClassDef whose value is an ``ast.Constant`` with
    a string value. The AST guardrail intentionally allows docstrings
    to MENTION the holdout boundary (the analyzer's docstring SHOULD
    say "do not call into holdout/critic" -- that is documentation, not
    a leak). Code-level string literals (e.g. inside an ``if`` body)
    are still flagged.
    """
    ids: set[int] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Module | ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef):
            body = getattr(node, "body", [])
            if (
                body
                and isinstance(body[0], ast.Expr)
                and isinstance(body[0].value, ast.Constant)
                and isinstance(body[0].value.value, str)
            ):
                ids.add(id(body[0].value))
    return ids


def test_analyzer_does_not_touch_critic_path() -> None:
    """KDD-2: ``analyze_iteration`` must not reference holdout / critic surfaces.

    Walks the function's AST and asserts every ``ast.Name``,
    ``ast.Attribute``, and ``ast.Constant`` (string literal) node is
    holdout-free. Docstrings are EXEMPT: the function's own docstring
    explicitly warns "DO NOT call into holdout.py..." -- that's
    documentation, not a leak. Code-level string literals (paths,
    error messages, format strings) are still flagged.

    A failure here means a future change broke the structural
    separation -- fix by routing the analyzer away from holdout/critic
    surfaces, NOT by relaxing this test.
    """
    src = inspect.getsource(analyze_iteration)
    tree = ast.parse(src)
    docstring_ids = _collect_docstring_node_ids(tree)

    leaked_identifiers: list[str] = []
    leaked_strings: list[str] = []

    for node in ast.walk(tree):
        # ast.Name -- bare identifier references like ``holdout.foo``
        if isinstance(node, ast.Name):
            for needle in _FORBIDDEN_IDENTIFIER_SUBSTRINGS:
                if needle in node.id:
                    leaked_identifiers.append(f"Name({node.id!r}) contains {needle!r}")
        # ast.Attribute -- attribute access like ``foo.holdout`` or
        # ``module.build_critic_prompt``
        elif isinstance(node, ast.Attribute):
            for needle in _FORBIDDEN_IDENTIFIER_SUBSTRINGS:
                if needle in node.attr:
                    leaked_identifiers.append(f"Attribute(attr={node.attr!r}) contains {needle!r}")
        # ast.Constant -- string literals (the only literal kind we
        # care about here; numeric/None/bool constants can't carry
        # a path string). Skip nodes that are docstrings.
        elif isinstance(node, ast.Constant):
            if isinstance(node.value, str) and id(node) not in docstring_ids:
                for needle in _FORBIDDEN_PATH_SUBSTRINGS:
                    if needle in node.value:
                        leaked_strings.append(f"Constant({node.value!r}) contains {needle!r}")
                for needle in _FORBIDDEN_IDENTIFIER_SUBSTRINGS:
                    if needle in node.value:
                        leaked_strings.append(f"Constant({node.value!r}) contains {needle!r}")

    assert not leaked_identifiers, (
        f"analyze_iteration references forbidden holdout/critic identifiers: {leaked_identifiers}"
    )
    assert not leaked_strings, (
        f"analyze_iteration embeds forbidden holdout/critic path strings: {leaked_strings}"
    )


def test_analyzer_module_does_not_import_holdout() -> None:
    """Companion to the AST walk: the mission_artifacts module-level
    imports must not include ``holdout`` either.

    Catches the "I'll just `import holdout` at module top" workaround
    that an LLM editor might propose to keep ``analyze_iteration``'s
    own body holdout-free while still pulling holdout into scope.
    """
    import void_furnace.mission_artifacts as ma_module

    src = inspect.getsource(ma_module)
    tree = ast.parse(src)
    bad_imports: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            mod = node.module or ""
            if "holdout" in mod or "critic" in mod:
                bad_imports.append(f"from {mod} import ...")
        elif isinstance(node, ast.Import):
            for alias in node.names:
                if "holdout" in alias.name or "critic" in alias.name:
                    bad_imports.append(f"import {alias.name}")
    assert not bad_imports, f"mission_artifacts module imports forbidden modules: {bad_imports}"


# ---------------------------------------------------------------------
# Per-HI verdict logic
# ---------------------------------------------------------------------


# Realistic MISSION fixture using the HI-5 retro shape: one dedicated
# test artifact for HI-5 + one in-path artifact for HI-3. HI-2 has no
# named artifact (purely behavioural invariant) and so is excluded
# from the analyzer's result dict by design.
_FIXTURE_MISSION = (
    "## Hard invariants\n"
    "- HI-2: divide(a, 0) raises ValueError containing 'divide by zero'.\n"
    "- HI-3: The Streamlit UI implementation lives in `src/void_furnace_calc/ui.py`.\n"
    "- HI-5: All math used by the CLI imports from ops. `cli.add is ops.add`. "
    "A dedicated test asserts these identity equalities.\n"
)
_FIXTURE_CLAUDE = "- `tests/test_hi5_identity.py` -- covers HI-5; identity assertions only.\n"


def _pr(
    *,
    number: int = 1,
    title: str = "factory: example",
    body: str = "",
    diff_files: list[str] | None = None,
    diff_content: str = "",
) -> dict[str, Any]:
    return {
        "number": number,
        "title": title,
        "body": body,
        "diff_files": diff_files or [],
        "diff_content": diff_content,
    }


def test_analyze_returns_pass_when_artifact_present_with_evidence() -> None:
    """HI-5 PASS: dedicated test file exists + diff carries substring evidence."""
    pr = _pr(
        body="Closes HI-5. Adds identity assertions.",
        diff_files=["tests/test_hi5_identity.py"],
        diff_content=(
            "+++ b/tests/test_hi5_identity.py\n"
            "+def test_identity():\n"
            "+    assert cli.add is ops.add\n"
        ),
    )
    verdicts = analyze_iteration(
        iteration_id=1,
        mission_md=_FIXTURE_MISSION,
        claude_md=_FIXTURE_CLAUDE,
        merged_prs=[pr],
    )
    assert verdicts["HI-5"] == "PASS"


def test_analyze_returns_fail_when_artifact_absent_but_cited() -> None:
    """HI-5 retro replay: PR cites HI-5 but the named test file is absent."""
    pr = _pr(
        body="Closes HI-5. Identity holds by construction.",
        diff_files=["src/void_furnace_calc/ops.py"],
        diff_content="+def add(a, b): return a + b\n",
    )
    verdicts = analyze_iteration(
        iteration_id=2,
        mission_md=_FIXTURE_MISSION,
        claude_md=_FIXTURE_CLAUDE,
        merged_prs=[pr],
    )
    assert verdicts["HI-5"] == "FAIL"


def test_analyze_returns_fail_on_tautological_test() -> None:
    """Substring evidence missing -- a test file with no reference to the
    cli.add/ops.add identity symbol is treated as tautological."""
    pr = _pr(
        body="Closes HI-5.",
        diff_files=["tests/test_hi5_identity.py"],
        diff_content=(
            "+++ b/tests/test_hi5_identity.py\n"
            "+def test_identity():\n"
            "+    assert True  # tautological\n"
        ),
    )
    verdicts = analyze_iteration(
        iteration_id=3,
        mission_md=_FIXTURE_MISSION,
        claude_md=_FIXTURE_CLAUDE,
        merged_prs=[pr],
    )
    assert verdicts["HI-5"] == "FAIL"


def test_analyze_returns_na_when_hi_not_targeted() -> None:
    """HI-5 N/A: no PR cites HI-5 AND no PR touches the named test file."""
    pr = _pr(
        body="Closes HI-3. UI rewrite.",
        diff_files=["src/void_furnace_calc/ui.py"],
        diff_content="+st.write('hi')\n",
    )
    verdicts = analyze_iteration(
        iteration_id=4,
        mission_md=_FIXTURE_MISSION,
        claude_md=_FIXTURE_CLAUDE,
        merged_prs=[pr],
    )
    assert verdicts["HI-5"] == "N/A"
    # HI-3 IS targeted (PR cites it AND touches the path) so it gets PASS.
    assert verdicts["HI-3"] == "PASS"


def test_analyze_returns_empty_dict_when_no_named_artifacts() -> None:
    """MISSION with no named artifacts (no path/function/test phrases)
    yields an empty verdict dict -- no signal, no key."""
    bare_mission = "## Hard invariants\n- HI-2: divide by zero raises ValueError.\n"
    verdicts = analyze_iteration(
        iteration_id=5,
        mission_md=bare_mission,
        claude_md="",
        merged_prs=[_pr()],
    )
    assert verdicts == {}


def test_analyze_handles_empty_merged_prs() -> None:
    """Iteration with no merged PRs -- every HI is N/A (nothing targeted)."""
    verdicts = analyze_iteration(
        iteration_id=6,
        mission_md=_FIXTURE_MISSION,
        claude_md=_FIXTURE_CLAUDE,
        merged_prs=[],
    )
    # HI-3 and HI-5 both have named artifacts; both N/A because no PRs.
    assert verdicts == {"HI-3": "N/A", "HI-5": "N/A"}


def test_analyze_iteration_id_does_not_change_verdicts() -> None:
    """``iteration_id`` is for logging only; same MISSION + same PRs
    yield identical verdicts regardless of id."""
    pr = _pr(
        body="HI-5 closed.",
        diff_files=["tests/test_hi5_identity.py"],
        diff_content="+assert cli.add is ops.add\n",
    )
    a = analyze_iteration(
        iteration_id=1,
        mission_md=_FIXTURE_MISSION,
        claude_md=_FIXTURE_CLAUDE,
        merged_prs=[pr],
    )
    b = analyze_iteration(
        iteration_id=999,
        mission_md=_FIXTURE_MISSION,
        claude_md=_FIXTURE_CLAUDE,
        merged_prs=[pr],
    )
    assert a == b


def test_analyze_multiple_prs_one_satisfies() -> None:
    """A multi-PR iteration -- one PR adding the named test passes the
    HI; the other PR's irrelevance doesn't drag the verdict down."""
    pr1 = _pr(
        number=10,
        body="Closes #1.",
        diff_files=["src/unrelated.py"],
        diff_content="+pass\n",
    )
    pr2 = _pr(
        number=11,
        body="Closes #2. Implements HI-5 identity coverage.",
        diff_files=["tests/test_hi5_identity.py"],
        diff_content="+assert cli.add is ops.add\n",
    )
    verdicts = analyze_iteration(
        iteration_id=7,
        mission_md=_FIXTURE_MISSION,
        claude_md=_FIXTURE_CLAUDE,
        merged_prs=[pr1, pr2],
    )
    assert verdicts["HI-5"] == "PASS"


def test_analyze_returns_fail_when_targeted_by_path_touch_only() -> None:
    """HI-5 targeted by a PR that touches the artifact path but the
    artifact's substring-evidence is missing (e.g. delete + readd with
    a tautology) -- FAIL not PASS."""
    pr = _pr(
        body="Closes #99.",  # No mention of HI-5
        diff_files=["tests/test_hi5_identity.py"],
        diff_content=("+++ b/tests/test_hi5_identity.py\n+def test_identity():\n+    pass\n"),
    )
    verdicts = analyze_iteration(
        iteration_id=8,
        mission_md=_FIXTURE_MISSION,
        claude_md=_FIXTURE_CLAUDE,
        merged_prs=[pr],
    )
    assert verdicts["HI-5"] == "FAIL"
