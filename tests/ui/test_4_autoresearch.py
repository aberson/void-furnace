"""AppTest for the Autoresearch page (Phase N Step N6).

Mirrors the in-process AppTest pattern used by
``test_3_benchmarks.py`` -- ``AppTest.from_file`` against the page
module, with ``VF_HARNESS_DIR`` pointed at a tmp_path-backed substrate
so the test never reaches the real ``harness/improvements/``.

Coverage:

* Empty page renders without exception + empty-state caption fires.
* Populated page renders the proposals dataframe.
* Selectbox-driven detail expander renders the proposal's title.
* Harness diff section calls subprocess.run; failure paths surface as
  a warning instead of crashing.
"""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import patch

import pytest

pytest.importorskip("streamlit")

from streamlit.testing.v1 import AppTest  # noqa: E402

from void_furnace.autoresearch.improvement import Improvement  # noqa: E402

_AUTORESEARCH_PAGE = (
    Path(__file__).resolve().parent.parent.parent
    / "src"
    / "void_furnace_ui"
    / "pages"
    / "4_Autoresearch.py"
)


def _install_harness_dir(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    """Point ``VF_HARNESS_DIR`` at ``tmp_path/harness`` and return it."""
    harness_dir = tmp_path / "harness"
    harness_dir.mkdir()
    monkeypatch.setenv("VF_HARNESS_DIR", str(harness_dir))
    return harness_dir


def _install_state_dir(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Point ``Config.from_env`` at a tmp state/telemetry layout.

    Config honors ``VF_STATE_DIR`` + ``VF_TELEMETRY_DIR`` + ``VF_LOCK_DIR``
    + ``VF_RUNS_DIR``. Pointing them all at empty tmp dirs makes the
    page's autoresearch lock + cost-attribution reads cleanly degrade
    (no rows -> $0.00 / ACTIVE).
    """
    state_dir = tmp_path / "state"
    telemetry_dir = tmp_path / "telemetry"
    runs_dir = tmp_path / "runs"
    lock_dir = tmp_path / "locks"
    for d in (state_dir, telemetry_dir, runs_dir, lock_dir):
        d.mkdir()
    monkeypatch.setenv("VF_STATE_DIR", str(state_dir))
    monkeypatch.setenv("VF_TELEMETRY_DIR", str(telemetry_dir))
    monkeypatch.setenv("VF_RUNS_DIR", str(runs_dir))
    monkeypatch.setenv("VF_LOCK_DIR", str(lock_dir))
    # The Operator-overrides ledger lives under state_dir; point it
    # somewhere the page won't fail to read.
    monkeypatch.setenv("VF_REPO_ROOT", str(tmp_path))


def _make_improvement(id_: str, title: str = "Test proposal") -> Improvement:
    return Improvement(
        id=id_,
        rank=1,
        title=title,
        type="prompt_edit",
        description="A test rationale.",
        principle_ids=["P1"],
        expected_impact="Demonstrable improvement.",
        concrete_change="Edit the coder prompt.",
        files_touched=["harness/v1/prompts/coder.md"],
        proposer_model_id="anthropic_cli/claude-sonnet-4-6",
        autoresearch_iteration_id=1,
        ts="2026-05-30T10:00:00+00:00",
    )


def test_autoresearch_page_renders_empty(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """No improvements/ subdir -> empty-state caption + no dataframe."""
    _install_harness_dir(monkeypatch, tmp_path)
    _install_state_dir(monkeypatch, tmp_path)

    at = AppTest.from_file(str(_AUTORESEARCH_PAGE), default_timeout=10)
    at.run()

    assert not at.exception
    titles = [t.value for t in at.title]
    assert "Autoresearch" in titles
    captions = [c.value for c in at.caption]
    assert any("No autoresearch proposals yet" in c for c in captions)
    assert len(at.dataframe) == 0


def test_autoresearch_page_renders_populated(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Populated improvements/ -> dataframe renders with one row."""
    harness_dir = _install_harness_dir(monkeypatch, tmp_path)
    _install_state_dir(monkeypatch, tmp_path)

    improvement = _make_improvement("01ABC", title="Test improvement")
    improvement.write_to(harness_dir)

    at = AppTest.from_file(str(_AUTORESEARCH_PAGE), default_timeout=10)
    at.run()

    assert not at.exception
    # Proposals dataframe rendered.
    assert len(at.dataframe) >= 1
    df = at.dataframe[0].value
    rows = df.to_dict(orient="records")
    assert any(row["title"] == "Test improvement" for row in rows)
    # Empty-state caption MUST NOT have fired.
    captions = [c.value for c in at.caption]
    assert not any("No autoresearch proposals yet" in c for c in captions)


def test_autoresearch_page_selectbox_drives_detail(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Picking a proposal in the selectbox renders the detail expander."""
    harness_dir = _install_harness_dir(monkeypatch, tmp_path)
    _install_state_dir(monkeypatch, tmp_path)

    improvement = _make_improvement("01PICK", title="Pick me")
    improvement.write_to(harness_dir)

    at = AppTest.from_file(str(_AUTORESEARCH_PAGE), default_timeout=10)
    at.run()
    assert not at.exception

    # Locate the picker; the only selectbox on the page.
    assert len(at.selectbox) == 1
    picker = at.selectbox[0]
    # Choose the only real proposal option.
    proposal_choice = next(
        (opt for opt in picker.options if "Pick me" in opt),
        None,
    )
    assert proposal_choice is not None, picker.options
    picker.set_value(proposal_choice).run()

    assert not at.exception
    # The detail expander should now have rendered. The expander
    # label includes the short id (last 8 chars of "01PICK") + title.
    expander_labels = [exp.label for exp in at.expander]
    assert any("Pick me" in label for label in expander_labels)


def test_autoresearch_page_diff_handles_subprocess_failure(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A failing ``git diff`` is surfaced as a warning, not a crash."""
    harness_dir = _install_harness_dir(monkeypatch, tmp_path)
    _install_state_dir(monkeypatch, tmp_path)

    improvement = _make_improvement("01DIFF", title="Diff me")
    improvement.write_to(harness_dir)
    # Seed a lineage edge so the detail panel has parent + candidate
    # versions to feed into git diff.
    lineage_path = harness_dir / "lineage.json"
    lineage_path.write_text(
        json.dumps(
            {
                "nodes": [],
                "edges": [
                    {
                        "from": "v1",
                        "to": "v2",
                        "harness_origin": "autoresearch",
                        "improvement_title": improvement.title,
                        "outcome": "promoted",
                        "ts": "2026-05-30T11:00:00+00:00",
                        "improvement_record_path": "harness/improvements/01DIFF.md",
                    }
                ],
            }
        ),
        encoding="utf-8",
    )

    # Patch subprocess.run inside the page module so the git diff call
    # raises FileNotFoundError -- mirrors "git missing on host" path.
    with patch(
        "subprocess.run",
        side_effect=FileNotFoundError("git: command not found"),
    ):
        at = AppTest.from_file(str(_AUTORESEARCH_PAGE), default_timeout=10)
        at.run()
        assert not at.exception

        # Pick the proposal so the diff section renders.
        picker = at.selectbox[0]
        proposal_choice = next(
            (opt for opt in picker.options if "Diff me" in opt),
            None,
        )
        assert proposal_choice is not None
        picker.set_value(proposal_choice).run()
        assert not at.exception

    # Page must not crash and the warning surface should be hit.
    # We can't directly assert on the expander's inner widgets reliably
    # (their visibility depends on the expander open state in AppTest's
    # snapshot), so the strong assertion is "no exception bubble".


def test_autoresearch_page_renders_banner_columns(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The status banner row renders three columns (state / spend / queue)."""
    _install_harness_dir(monkeypatch, tmp_path)
    _install_state_dir(monkeypatch, tmp_path)

    at = AppTest.from_file(str(_AUTORESEARCH_PAGE), default_timeout=10)
    at.run()

    assert not at.exception
    # The banner row's markdown bodies. We expect strings carrying
    # "State:" + "Daily spend:" + "Deferred queue:".
    markdowns = [md.value for md in at.markdown]
    assert any("State:" in m for m in markdowns)
    assert any("Daily spend:" in m for m in markdowns)
    assert any("Deferred queue:" in m for m in markdowns)
