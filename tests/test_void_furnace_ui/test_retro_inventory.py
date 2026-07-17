"""Behavior tests for retro_inventory.

Includes a LIVE test against the real
`documentation/retrospectives/2026-05-13-void_furnace_calc.md` -- the
load-bearing regression guard for the retro convention. If the file's
filename pattern or PR-cite syntax drifts, this test catches it.
"""

from __future__ import annotations

from pathlib import Path

from void_furnace_ui.services.retro_inventory import (
    MergedPR,
    Retro,
    RipePR,
    find_ripe_for_retro,
    list_retros,
    retro_in_iteration_window,
)


def test_empty_dir_returns_empty_tuple(tmp_path: Path) -> None:
    empty = tmp_path / "empty-retros"
    empty.mkdir()
    assert list_retros(empty) == ()


def test_missing_dir_returns_empty_tuple(tmp_path: Path) -> None:
    missing = tmp_path / "does-not-exist"
    assert list_retros(missing) == ()


def test_skips_files_with_non_matching_filenames(tmp_path: Path) -> None:
    d = tmp_path / "retros"
    d.mkdir()
    (d / "README.md").write_text("# notes\n", encoding="utf-8")
    (d / "scratch.txt").write_text("ignored\n", encoding="utf-8")
    (d / "2026-05-13-target.md").write_text("# Retro\nPR #1\n", encoding="utf-8")

    out = list_retros(d)

    # Only the well-formed file lands.
    assert len(out) == 1
    assert out[0].target == "target"
    assert out[0].pr_numbers_cited == (1,)


def test_parses_pr_cites_and_sorts_by_date_desc(tmp_path: Path) -> None:
    d = tmp_path / "retros"
    d.mkdir()
    (d / "2026-04-01-foo.md").write_text(
        "# Retro\n\n## Context\n- PR #11, PR #22\n",
        encoding="utf-8",
    )
    (d / "2026-05-15-bar.md").write_text(
        "# Retro\n\n## Context\n- Reviewed PR #33 and PR #44.\n",
        encoding="utf-8",
    )
    (d / "2026-05-01-foo.md").write_text(
        "# Retro\n\n## Context\n- PR #11, PR #99\n",
        encoding="utf-8",
    )

    out = list_retros(d)

    assert [r.date for r in out] == ["2026-05-15", "2026-05-01", "2026-04-01"]
    assert out[0].target == "bar"
    assert out[0].pr_numbers_cited == (33, 44)
    assert out[1].pr_numbers_cited == (11, 99)
    assert out[2].pr_numbers_cited == (11, 22)


def test_deduplicates_pr_cites_within_one_retro(tmp_path: Path) -> None:
    d = tmp_path / "retros"
    d.mkdir()
    (d / "2026-05-15-t.md").write_text(
        "## Context\n- PR #5 again PR #5 once more PR #5\n",
        encoding="utf-8",
    )
    out = list_retros(d)
    assert out[0].pr_numbers_cited == (5,)


def test_find_ripe_excludes_cited_prs() -> None:
    merged = (
        MergedPR(number=5, title="t5", merged_at="2026-05-13T00:00:00+00:00", url="u5"),
        MergedPR(number=8, title="t8", merged_at="2026-05-14T00:00:00+00:00", url="u8"),
        MergedPR(number=9, title="t9", merged_at="2026-05-15T00:00:00+00:00", url="u9"),
        MergedPR(number=11, title="t11", merged_at="2026-05-16T00:00:00+00:00", url="u11"),
    )
    retros = (Retro(path=Path("x.md"), date="2026-05-13", target="t", pr_numbers_cited=(5, 8)),)

    ripe = find_ripe_for_retro(merged, retros)

    assert all(isinstance(p, RipePR) for p in ripe)
    assert {p.number for p in ripe} == {9, 11}
    # merged_at desc
    assert [p.number for p in ripe] == [11, 9]


def test_find_ripe_no_retros_returns_all_merged() -> None:
    merged = (
        MergedPR(number=1, title="a", merged_at="2026-05-13T00:00:00+00:00", url="u1"),
        MergedPR(number=2, title="b", merged_at="2026-05-14T00:00:00+00:00", url="u2"),
    )
    ripe = find_ripe_for_retro(merged, ())
    assert [p.number for p in ripe] == [2, 1]


def test_find_ripe_all_cited_returns_empty() -> None:
    merged = (MergedPR(number=1, title="a", merged_at="2026-05-13T00:00:00+00:00", url="u1"),)
    retros = (Retro(path=Path("x.md"), date="2026-05-13", target="t", pr_numbers_cited=(1,)),)
    assert find_ripe_for_retro(merged, retros) == ()


def test_live_retro_2026_05_13_parses_with_pr_5_8() -> None:
    """LIVE regression guard: real retro file under documentation/retrospectives/.

    If the filename pattern or PR-cite syntax in the real file drifts,
    this test fails -- exactly the convention-divergence we want to
    catch before the UI's ripe-for-retro logic silently mis-reports.

    Note on PR coverage: the live file cites PR #5 (ops module) and PR
    #8 (Streamlit UI). PR #9 was a separate post-retro merge and is
    intentionally NOT in this file's `## Context` -- the regression
    guard pins what the file actually says, not what plan-stage memory
    snapshots once asserted.
    """
    here = Path(__file__).resolve()
    repo = here.parent.parent.parent
    retros_dir = repo / "documentation" / "retrospectives"
    assert retros_dir.is_dir(), f"expected {retros_dir} to exist"

    out = list_retros(retros_dir)
    assert len(out) >= 1, f"expected at least one retro in {retros_dir}"

    matching = [r for r in out if r.path.name == "2026-05-13-void_furnace_calc.md"]
    assert len(matching) == 1, f"missing 2026-05-13-void_furnace_calc.md in {out}"
    retro = matching[0]
    assert retro.date == "2026-05-13"
    assert retro.target == "void_furnace_calc"
    # Set comparison so a future addition of more PR-cites (e.g. PR #9
    # added on a re-edit) doesn't false-positive break this guard.
    assert {5, 8}.issubset(set(retro.pr_numbers_cited)), (
        f"PRs 5 and 8 should be cited; got {retro.pr_numbers_cited}"
    )


def test_find_ripe_against_live_retro_excludes_cited_prs() -> None:
    """LIVE wiring test: real retro + synthetic merged PRs -> PR #9 is ripe.

    This is the missing test_quality reviewer flagged in iter-1: prior
    `find_ripe_for_retro` coverage stubbed both inputs (hand-rolled
    MergedPR + hand-rolled Retro). This test exercises the actual file
    parser feeding into the set-difference logic. If `list_retros`
    silently drops PR #5 or #8 (e.g. a regex regression), or if
    `find_ripe_for_retro` flips the predicate, we catch it here.
    """
    here = Path(__file__).resolve()
    repo = here.parent.parent.parent
    retros_dir = repo / "documentation" / "retrospectives"
    assert retros_dir.is_dir()

    retros = list_retros(retros_dir)

    # Synthetic merged PRs sized to the real 2026-05-13 retro's coverage:
    # PR #5 + PR #8 are cited in the live file; PR #9 is not.
    merged_prs = (
        MergedPR(
            number=5,
            title="feat: ops module (calc_lib.ops)",
            merged_at="2026-05-13T12:00:00+00:00",
            url="https://github.com/aberson/void_furnace_calc/pull/5",
        ),
        MergedPR(
            number=8,
            title="feat: Streamlit UI scaffold",
            merged_at="2026-05-14T12:00:00+00:00",
            url="https://github.com/aberson/void_furnace_calc/pull/8",
        ),
        MergedPR(
            number=9,
            title="feat: HI-5 identity tests",
            merged_at="2026-05-15T12:00:00+00:00",
            url="https://github.com/aberson/void_furnace_calc/pull/9",
        ),
    )

    ripe = find_ripe_for_retro(merged_prs, retros)

    # PR #5 and #8 must be excluded (they're cited in the live retro).
    # PR #9 must be included (no retro cites it).
    ripe_numbers = {p.number for p in ripe}
    assert 5 not in ripe_numbers, "PR #5 is cited in live retro, must not be ripe"
    assert 8 not in ripe_numbers, "PR #8 is cited in live retro, must not be ripe"
    assert 9 in ripe_numbers, "PR #9 is not cited anywhere, must be ripe"


# ──────────────────────────────────────────────────────────────────────
# retro_in_iteration_window — Phase A Step 3 iter-2 F2 regression set
# ──────────────────────────────────────────────────────────────────────


def _retro_with_pr(pr_number: int) -> Retro:
    """Minimal Retro fixture for window-filter tests."""
    return Retro(
        path=Path(f"/tmp/2026-05-15-target-{pr_number}.md"),
        date="2026-05-15",
        target="target",
        pr_numbers_cited=(pr_number,),
    )


def _merged_pr(pr_number: int, merged_at: str) -> MergedPR:
    return MergedPR(
        number=pr_number,
        title=f"feat: PR #{pr_number}",
        merged_at=merged_at,
        url=f"https://example.invalid/pr/{pr_number}",
    )


def test_window_cross_format_z_after_start_admits_retro() -> None:
    """PR merged 1h AFTER iteration start matches across `Z` vs `+00:00`.

    Reproduces the F2 iter-1 trap: gh's ``merged_at`` ends in ``Z``,
    Python's ``datetime.now(UTC).isoformat()`` ends in ``+00:00``. Raw
    lex compare disagrees with the wall clock at byte 19. The fix
    normalizes to ``datetime`` objects -- this test fails closed if
    that normalization regresses.
    """
    retro = _retro_with_pr(42)
    pr = _merged_pr(42, "2026-05-15T08:00:00Z")  # gh-shaped
    by_number = {pr.number: pr}

    # Iteration started 1h BEFORE the PR merge, no end (open).
    assert (
        retro_in_iteration_window(
            retro,
            started_at="2026-05-15T07:00:00+00:00",  # Python-shaped
            ended_at=None,
            merged_prs_by_number=by_number,
        )
        is True
    )


def test_window_cross_format_z_before_start_rejects_retro() -> None:
    """PR merged 1h BEFORE iteration start must NOT be admitted.

    This is the exact lex-compare bug: at byte 19, ``'Z'`` (0x5A) >
    ``'+'`` (0x2B), so the iter-1 string compare would say
    ``"2026-05-15T08:00:00Z" > "2026-05-15T09:00:00+00:00"`` and
    wrongly admit the PR. With timestamp normalization in place, the
    compare goes the right way.
    """
    retro = _retro_with_pr(42)
    pr = _merged_pr(42, "2026-05-15T08:00:00Z")  # gh-shaped, before iteration
    by_number = {pr.number: pr}

    # Iteration started 1h AFTER the PR merge.
    assert (
        retro_in_iteration_window(
            retro,
            started_at="2026-05-15T09:00:00+00:00",  # Python-shaped
            ended_at=None,
            merged_prs_by_number=by_number,
        )
        is False
    )


def test_window_with_closed_iteration_end_excludes_later_pr() -> None:
    """A PR merged AFTER ``ended_at`` is NOT admitted.

    Sanity check that ``ended_at`` (when present) is respected and
    parsed across the same Z/+00:00 boundary.
    """
    retro = _retro_with_pr(7)
    pr = _merged_pr(7, "2026-05-15T15:00:00Z")  # gh-shaped, after ended_at
    by_number = {pr.number: pr}

    assert (
        retro_in_iteration_window(
            retro,
            started_at="2026-05-15T08:00:00+00:00",
            ended_at="2026-05-15T12:00:00+00:00",
            merged_prs_by_number=by_number,
        )
        is False
    )


def test_window_with_closed_iteration_includes_pr_within() -> None:
    """A PR merged INSIDE [started_at, ended_at] is admitted."""
    retro = _retro_with_pr(7)
    pr = _merged_pr(7, "2026-05-15T10:00:00Z")
    by_number = {pr.number: pr}

    assert (
        retro_in_iteration_window(
            retro,
            started_at="2026-05-15T08:00:00+00:00",
            ended_at="2026-05-15T12:00:00+00:00",
            merged_prs_by_number=by_number,
        )
        is True
    )


def test_window_pr_not_in_merged_map_is_skipped() -> None:
    """Retro citing a PR that's absent from the merged-by-number map.

    Mirrors gh's default merged-PR list cap: a PR cited in an old retro
    might not appear in the recent-merged feed. The filter must skip
    cleanly (no key errors) and return ``False`` rather than admit
    spuriously.
    """
    retro = _retro_with_pr(999)
    by_number: dict[int, MergedPR] = {}

    assert (
        retro_in_iteration_window(
            retro,
            started_at="2026-05-15T08:00:00+00:00",
            ended_at=None,
            merged_prs_by_number=by_number,
        )
        is False
    )


def test_window_unparseable_started_at_fails_closed() -> None:
    """An iteration with garbage ``started_at`` returns False (no admission)."""
    retro = _retro_with_pr(1)
    pr = _merged_pr(1, "2026-05-15T08:00:00Z")
    by_number = {pr.number: pr}

    assert (
        retro_in_iteration_window(
            retro,
            started_at="not-a-timestamp",
            ended_at=None,
            merged_prs_by_number=by_number,
        )
        is False
    )


def test_window_unparseable_pr_merged_at_is_skipped() -> None:
    """A PR with garbage merged_at is silently skipped (not crashed on)."""
    retro = _retro_with_pr(1)
    pr = _merged_pr(1, "not-a-timestamp")
    by_number = {pr.number: pr}

    assert (
        retro_in_iteration_window(
            retro,
            started_at="2026-05-15T08:00:00+00:00",
            ended_at=None,
            merged_prs_by_number=by_number,
        )
        is False
    )
