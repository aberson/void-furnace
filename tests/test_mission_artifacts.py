"""Unit tests for :mod:`void_furnace.mission_artifacts`.

Phase 1.6 P1: deterministic pre-flight that catches PRs claiming to
implement an HI but missing the dedicated artifact MISSION named.

The live-MISSION regression-guard test at the bottom is LOAD-BEARING:
if it fails, the live PR-#8 elision pattern (HI-5 cited but
``tests/test_hi5_identity.py`` not present) goes uncaught.
"""

from __future__ import annotations

from pathlib import Path

from void_furnace.mission_artifacts import (
    NamedArtifact,
    cited_his,
    find_missing,
    parse_named_artifacts,
    scope_to_cited_his,
)

# --------------------------------------------------------------------- #
# Test fixtures live next to this file
# --------------------------------------------------------------------- #

FIXTURES_DIR = Path(__file__).parent / "fixtures"


# --------------------------------------------------------------------- #
# Parser positive tests -- one per phrasing
# --------------------------------------------------------------------- #


def test_parse_dedicated_test_with_claude_correlation() -> None:
    """``dedicated test`` + CLAUDE.md correlation resolves the path."""
    mission = "- HI-5: invariant text.\n  A dedicated test asserts these identity equalities.\n"
    claude = "- `tests/test_hi5_identity.py` -- covers HI-5; identity assertions only.\n"
    artifacts = parse_named_artifacts(mission, claude)
    assert len(artifacts) == 1
    assert artifacts[0].kind == "test_file"
    assert artifacts[0].value == "tests/test_hi5_identity.py"
    assert artifacts[0].cited_hi == "HI-5"
    assert "dedicated test" in artifacts[0].source_excerpt


def test_parse_regression_test_with_claude_correlation() -> None:
    """``regression test`` phrasing also triggers the test_file path."""
    mission = "- HI-2: bounded outputs.\n  A regression test pins this contract.\n"
    claude = "- `tests/test_hi2_bounds.py` -- covers HI-2 (output bounds).\n"
    artifacts = parse_named_artifacts(mission, claude)
    assert len(artifacts) == 1
    assert artifacts[0].kind == "test_file"
    assert artifacts[0].value == "tests/test_hi2_bounds.py"
    assert artifacts[0].cited_hi == "HI-2"


def test_parse_in_path_phrase() -> None:
    """``in `<path>` `` produces a path artifact."""
    mission = "- HI-3: implementation lives in `src/void_furnace_calc/ops.py`.\n"
    artifacts = parse_named_artifacts(mission, "")
    assert len(artifacts) == 1
    assert artifacts[0].kind == "path"
    assert artifacts[0].value == "src/void_furnace_calc/ops.py"
    assert artifacts[0].cited_hi == "HI-3"


def test_parse_function_named_phrase() -> None:
    """``function named `<name>` `` produces a function artifact."""
    mission = "- HI-7: provide a function named `validate_input` for callers.\n"
    artifacts = parse_named_artifacts(mission, "")
    assert len(artifacts) == 1
    assert artifacts[0].kind == "function"
    assert artifacts[0].value == "validate_input"
    assert artifacts[0].cited_hi == "HI-7"


def test_parse_named_with_function_default() -> None:
    """Bare ``named `<name>` `` with a plain identifier defaults to function."""
    mission = "- HI-4: a helper named `normalize` rounds values.\n"
    artifacts = parse_named_artifacts(mission, "")
    assert len(artifacts) == 1
    assert artifacts[0].kind == "function"
    assert artifacts[0].value == "normalize"


def test_parse_named_with_py_module_heuristic() -> None:
    """Bare ``named `<name>.py` `` classifies as module via heuristic."""
    mission = "- HI-8: math entirely lives in a module named `ops.py`.\n"
    artifacts = parse_named_artifacts(mission, "")
    assert len(artifacts) == 1
    assert artifacts[0].kind == "module"
    assert artifacts[0].value == "ops.py"


def test_parse_named_with_dotted_import_module_heuristic() -> None:
    """Bare ``named `<dotted.import.path>` `` classifies as module."""
    mission = "- HI-9: importable as a module named `void_furnace_calc.ops`.\n"
    artifacts = parse_named_artifacts(mission, "")
    assert len(artifacts) == 1
    assert artifacts[0].kind == "module"
    assert artifacts[0].value == "void_furnace_calc.ops"


# --------------------------------------------------------------------- #
# Parser negative tests
# --------------------------------------------------------------------- #


def test_parse_no_named_artifacts_returns_empty_tuple() -> None:
    """MISSION text with no canonical phrasings -> empty tuple."""
    mission = "- HI-1: pure functions only.\n- HI-2: no I/O.\n- HI-3: typed inputs.\n"
    artifacts = parse_named_artifacts(mission, "")
    assert artifacts == ()


def test_parse_function_named_takes_precedence_over_bare_named() -> None:
    """The ``function named`` pattern wins over bare ``named`` on the same span.

    Without precedence, the bare-``named`` pattern would also match this
    text and produce a duplicate artifact. The consumed-spans guard
    prevents that.
    """
    mission = "- HI-1: provide a function named `add` somewhere.\n"
    artifacts = parse_named_artifacts(mission, "")
    assert len(artifacts) == 1
    assert artifacts[0].kind == "function"
    assert artifacts[0].value == "add"


# --------------------------------------------------------------------- #
# CLAUDE.md correlation
# --------------------------------------------------------------------- #


def test_correlation_negative_drops_artifact_under_specified_governance() -> None:
    """MISSION names "dedicated test" but CLAUDE.md has no HI-N entry.

    Per the false-negative-preferable-to-false-positive trade-off
    documented at the module top, the artifact is dropped (not in the
    tuple) -- we do NOT fail the PR on under-specified governance.
    """
    mission = "- HI-5: invariant text.\n  A dedicated test asserts these equalities.\n"
    claude = "- `tests/test_other.py` -- covers HI-1 only.\n"
    artifacts = parse_named_artifacts(mission, claude)
    assert artifacts == ()


def test_correlation_fallback_substring_search() -> None:
    """Fallback path: directed regex misses but HI-N + .py path on same line."""
    mission = "- HI-5: invariant text.\n  A dedicated test asserts these equalities.\n"
    # No "covers HI-5" phrasing -- only the HI label + path co-occur on the line.
    claude = "- HI-5 is checked by `tests/test_hi5_identity.py` in the suite.\n"
    artifacts = parse_named_artifacts(mission, claude)
    assert len(artifacts) == 1
    assert artifacts[0].value == "tests/test_hi5_identity.py"
    assert artifacts[0].cited_hi == "HI-5"


# --------------------------------------------------------------------- #
# cited_hi extraction rule
# --------------------------------------------------------------------- #


def test_cited_hi_picks_most_recent_label_before_match() -> None:
    """MISSION with HI-3 then HI-5 then artifact-phrase -> cited_hi == "HI-5".

    Consistent with the linear-scan rule: the MOST RECENT HI label seen
    before the phrase wins.
    """
    mission = "- HI-3: bounds.\n- HI-5: identity equalities.\n  A dedicated test asserts these.\n"
    claude = "- `tests/test_hi5.py` -- covers HI-5.\n"
    artifacts = parse_named_artifacts(mission, claude)
    assert len(artifacts) == 1
    assert artifacts[0].cited_hi == "HI-5"


def test_cited_hi_is_none_when_no_hi_label_precedes_match() -> None:
    """Phrase before any HI label -> cited_hi is None (NOT empty string).

    Consistent with the ``str | None`` dataclass annotation.
    """
    mission = "Overview: shared helpers live in `src/shared/util.py`.\n- HI-1: ...\n"
    artifacts = parse_named_artifacts(mission, "")
    # The ``in `<path>` `` pattern fires; cited_hi should be None
    # because no HI label preceded the match offset.
    assert len(artifacts) == 1
    assert artifacts[0].cited_hi is None


# --------------------------------------------------------------------- #
# find_missing tests
# --------------------------------------------------------------------- #


def test_find_missing_test_file_present_in_diff() -> None:
    """test_file artifact present in diff_paths -> not missing."""
    artifact = NamedArtifact(
        kind="test_file",
        value="tests/test_x.py",
        cited_hi="HI-1",
        source_excerpt="A dedicated test ...",
    )
    missing = find_missing((artifact,), ["tests/test_x.py"], [])
    assert missing == ()


def test_find_missing_test_file_present_in_tree_only() -> None:
    """test_file artifact present in pre-existing tree -> not missing.

    The artifact was added by a prior PR; the current PR doesn't touch
    it but the file lives in the tree, so the named-artifact
    requirement is still satisfied.
    """
    artifact = NamedArtifact(
        kind="test_file",
        value="tests/test_x.py",
        cited_hi="HI-1",
        source_excerpt="A dedicated test ...",
    )
    missing = find_missing((artifact,), [], ["tests/test_x.py", "other.py"])
    assert missing == ()


def test_find_missing_test_file_absent_in_both() -> None:
    """test_file artifact missing from BOTH diff and tree -> missing."""
    artifact = NamedArtifact(
        kind="test_file",
        value="tests/test_hi5_identity.py",
        cited_hi="HI-5",
        source_excerpt="A dedicated test ...",
    )
    missing = find_missing((artifact,), ["src/lib.py"], ["src/lib.py", "README.md"])
    assert missing == (artifact,)


def test_find_missing_content_artifacts_are_never_flagged() -> None:
    """function / module (content-SYMBOL) artifacts are NOT enforced by the
    path-based pre-flight -- they're deferred to the critic regardless of
    whether any path happens to contain the symbol.

    Regression for the live 2026-06-01 bug: the diff/tree inputs are FILE-PATH
    lists, so a content symbol like ``st.session_state`` (HI-3, module kind)
    could never match a path and was ALWAYS false-flagged missing -- even when
    the UI used it 38 times. find_missing now never flags content artifacts.
    """
    func = NamedArtifact(kind="function", value="normalize", cited_hi=None, source_excerpt="...")
    mod = NamedArtifact(
        kind="module", value="st.session_state", cited_hi="HI-3", source_excerpt="..."
    )
    # Neither symbol appears in any PATH; both are still treated as present.
    assert find_missing((func, mod), ["src/lib.py"], ["src/lib.py", "README.md"]) == ()
    # And a path that happens to contain the substring is likewise fine.
    assert find_missing((func,), [], ["src/normalize_helpers.py"]) == ()


def test_find_missing_still_enforces_file_artifacts() -> None:
    """File artifacts (test_file / path) ARE still enforced: a named file
    absent from both diff and tree is flagged missing (the backstop's real job)."""
    art = NamedArtifact(
        kind="test_file", value="tests/test_hi5_identity.py", cited_hi="HI-5", source_excerpt="..."
    )
    assert find_missing((art,), ["src/lib.py"], ["src/lib.py"]) == (art,)
    assert find_missing((art,), ["tests/test_hi5_identity.py"], []) == ()


# --------------------------------------------------------------------- #
# LOAD-BEARING: live-MISSION regression guard
# --------------------------------------------------------------------- #


def test_live_mission_hi5_identity_test_resolves() -> None:
    """The live retro case: void_furnace_calc/MISSION.md HI-5 + its CLAUDE.md.

    If this test fails, the live PR-#8 elision pattern (HI-5 cited but
    ``tests/test_hi5_identity.py`` not added) goes uncaught and the
    factory's morning round-two calculator run is exposed to the same
    failure mode that closed Phase 1.6.

    Fixtures are copies of the sibling repo's current files, captured
    in tests/fixtures/ rather than read from a sibling path -- per
    ``.claude/rules/substrate-testing.md`` (mocking guidance: paste
    real captures), and to avoid coupling factory tests to the target
    repo's working tree (which the factory will later wipe during
    reset-target.sh runs).
    """
    mission_md = (FIXTURES_DIR / "mission_md.txt").read_text(encoding="utf-8")
    claude_md = (FIXTURES_DIR / "claude_md.txt").read_text(encoding="utf-8")
    artifacts = parse_named_artifacts(mission_md, claude_md)
    hi5_test_artifacts = [
        a for a in artifacts if a.value == "tests/test_hi5_identity.py" and a.cited_hi == "HI-5"
    ]
    assert len(hi5_test_artifacts) >= 1, (
        f"Expected at least one NamedArtifact resolving HI-5's dedicated test "
        f"to tests/test_hi5_identity.py. Got: {artifacts}"
    )


# --------------------------------------------------------------------- #
# #152: HI-citation scoping. ``cited_his`` + ``scope_to_cited_his``
# narrow the pre-flight to the HI(s) the linked issue declares.
# --------------------------------------------------------------------- #


def test_cited_his_extracts_all_labels() -> None:
    text = "Covers HI-2 and also HI-10. Mentions HI-2 again."
    assert cited_his(text) == frozenset({"HI-2", "HI-10"})


def test_cited_his_empty_or_unlabelled_returns_empty() -> None:
    assert cited_his("") == frozenset()
    assert cited_his("no invariants referenced here") == frozenset()


def test_cited_his_excludes_out_of_scope_section() -> None:
    """An HI named only under an 'Out of scope' heading is NOT a cited HI.

    Regression for the live 2026-06-01 bug: the ops seed (#65) covered
    HI-1/HI-2 but listed 'HI-5 identity test (Issue 4)' under
    '## Out of scope'. The validator pre-flight read that as a citation
    and demanded HI-5's tests/test_hi5_identity.py -> false NEEDS_FIX.
    """
    body = (
        "## Hard invariants covered\n"
        "- HI-1 (signatures)\n"
        "- HI-2 (divide-by-zero)\n\n"
        "## Out of scope\n"
        "- CLI (Issue 2).\n"
        "- HI-5 identity test (Issue 4).\n\n"
        "## Acceptance\n"
        "- HI-1 and HI-2 fully covered.\n"
    )
    assert cited_his(body) == frozenset({"HI-1", "HI-2"})


def test_cited_his_out_of_scope_strip_preserves_positive_citation() -> None:
    """A seed that legitimately TARGETS an HI (e.g. the HI-5 identity seed)
    keeps that citation even if it also has an Out-of-scope section."""
    body = (
        "## Goal\n"
        "Add the HI-5 identity regression test.\n\n"
        "## Out of scope\n"
        "- HI-1 ops changes (already shipped).\n"
    )
    assert cited_his(body) == frozenset({"HI-5"})


def test_scope_to_cited_his_keeps_only_cited() -> None:
    a_hi2 = NamedArtifact(kind="path", value="x.py", cited_hi="HI-2", source_excerpt="")
    a_hi3 = NamedArtifact(kind="path", value="st.session_state", cited_hi="HI-3", source_excerpt="")
    a_none = NamedArtifact(kind="path", value="z.py", cited_hi=None, source_excerpt="")
    scoped = scope_to_cited_his((a_hi2, a_hi3, a_none), frozenset({"HI-2"}))
    assert scoped == (a_hi2,)


def test_scope_to_cited_his_empty_cited_drops_all() -> None:
    a_hi3 = NamedArtifact(kind="path", value="st.session_state", cited_hi="HI-3", source_excerpt="")
    assert scope_to_cited_his((a_hi3,), frozenset()) == ()


def test_scope_to_cited_his_drops_none_cited_artifact() -> None:
    a_none = NamedArtifact(kind="path", value="z.py", cited_hi=None, source_excerpt="")
    assert scope_to_cited_his((a_none,), frozenset({"HI-2"})) == ()


def test_st_session_state_symbol_scoped_in_but_deferred_to_critic() -> None:
    """End-to-end at the analyzer layer: parse -> scope -> find_missing.

    MISSION names ``st.session_state`` under HI-3. The #152 scoping drops it
    for an HI-2 task. For an HI-3 task it IS scoped in -- but it's a code
    SYMBOL, not a file, so the path-based pre-flight does NOT flag it
    (deferred to the critic, which reads the diff). This is the 2026-06-02
    fix: the path-checked pre-flight false-flagged the single-surface UI #82
    for "missing st.session_state" twice (it used it 38x) and escalated it.
    """
    mission = (
        "## Hard invariants\n\n"
        "- HI-2: divide raises ValueError.\n"
        "- HI-3: UI state. State is held in `st.session_state`.\n"
    )
    artifacts = parse_named_artifacts(mission, "")
    # The artifact is parsed and cited under HI-3.
    assert any(a.value == "st.session_state" and a.cited_hi == "HI-3" for a in artifacts)

    # Issue cites HI-2 only -> the HI-3 artifact is out of scope (#152 fix).
    scoped_hi2 = scope_to_cited_his(artifacts, cited_his("Task targets HI-2, test-only."))
    assert find_missing(scoped_hi2, ["tests/test_divide.py"], []) == ()

    # Issue cites HI-3 -> the artifact IS scoped in, but find_missing defers
    # it (a symbol, not a file) -> NOT flagged. The critic verifies it.
    scoped_hi3 = scope_to_cited_his(artifacts, cited_his("Task targets HI-3."))
    assert any(a.value == "st.session_state" for a in scoped_hi3)  # scoping worked
    assert find_missing(scoped_hi3, ["tests/test_divide.py"], []) == ()  # but not flagged
