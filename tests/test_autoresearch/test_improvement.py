"""Tests for void_furnace.autoresearch.improvement (Phase N Step N0).

Improvement is the data record passed from the autoresearch Proposer
to the Promotion Gate; promoted instances get written to
``harness/improvements/<id>.md``. The round-trip (dataclass -> JSON ->
dataclass and dataclass -> markdown -> dataclass) must be exact so
Phase N's gate + lineage edge can rely on equivalence.
"""

from __future__ import annotations

import dataclasses
import json
from pathlib import Path

import pytest

from void_furnace.autoresearch import Improvement


def _sample(**overrides: object) -> Improvement:
    """Build a fully-populated Improvement; tests override individual fields."""
    base: dict[str, object] = {
        "id": "01HZ7Q8X2YEXAMPLEULID0001",
        "rank": 1,
        "title": "Strengthen critic prompt with KDD-2 reminder",
        "type": "prompt_edit",
        "description": (
            "The critic intermittently forgets the holdout principle when "
            "scoring multi-PR sequences. Inlining the KDD-2 short form at "
            "the top of the prompt nudges the model back."
        ),
        "principle_ids": ["KDD-2", "KDD-9"],
        "expected_impact": "Critic rejection rate on accept-bias PRs drops ~5%.",
        "concrete_change": ("Prepend two lines to harness/v2/prompts/critic.md citing KDD-2."),
        "files_touched": ["harness/v2/prompts/critic.md"],
        "proposer_model_id": "anthropic_cli/claude-sonnet-4-6",
        "autoresearch_iteration_id": 3,
        "ts": "2026-05-30T12:34:56+00:00",
    }
    base.update(overrides)
    return Improvement(**base)  # type: ignore[arg-type]


# ---------------------------------------------------------------------
# Construction + frozen-ness
# ---------------------------------------------------------------------


def test_construction_with_all_required_fields() -> None:
    imp = _sample()
    assert imp.id == "01HZ7Q8X2YEXAMPLEULID0001"
    assert imp.rank == 1
    assert imp.target == "harness"
    assert imp.type == "prompt_edit"
    assert imp.files_touched == ["harness/v2/prompts/critic.md"]


def test_frozen_dataclass_raises_on_mutation() -> None:
    imp = _sample()
    with pytest.raises(dataclasses.FrozenInstanceError):
        imp.rank = 2  # type: ignore[misc]


def test_target_defaults_to_harness_when_omitted() -> None:
    imp = Improvement(
        id="01HZ7Q8X2YEXAMPLEULID0002",
        rank=2,
        title="t",
        type="model_swap",
        description="d",
        principle_ids=[],
        expected_impact="e",
        concrete_change="c",
        files_touched=[],
        proposer_model_id="m",
        autoresearch_iteration_id=1,
        ts="2026-05-30T00:00:00+00:00",
    )
    assert imp.target == "harness"


# ---------------------------------------------------------------------
# JSON round-trip
# ---------------------------------------------------------------------


def test_to_from_json_round_trip() -> None:
    original = _sample()
    s = original.to_json()
    # to_json emits a sorted-keys JSON object so diffs are stable.
    parsed = json.loads(s)
    assert isinstance(parsed, dict)
    assert parsed["id"] == original.id
    rebuilt = Improvement.from_json(s)
    assert rebuilt == original


def test_from_json_setdefault_fills_in_missing_target() -> None:
    """RN10: future Phase 3 may add new fields with defaults; from_json
    should tolerate absence by inserting the class-level default.
    """
    payload = {
        "id": "01HZ7Q8X2YEXAMPLEULID0003",
        "rank": 1,
        "title": "t",
        "type": "prompt_edit",
        "description": "d",
        "principle_ids": [],
        "expected_impact": "e",
        "concrete_change": "c",
        "files_touched": [],
        "proposer_model_id": "m",
        "autoresearch_iteration_id": 1,
        "ts": "2026-05-30T00:00:00+00:00",
        # NOTE: 'target' intentionally omitted; must default to "harness".
    }
    imp = Improvement.from_json(json.dumps(payload))
    assert imp.target == "harness"


def test_from_json_rejects_non_object_top_level() -> None:
    with pytest.raises(ValueError, match="top-level must be an object"):
        Improvement.from_json("[]")


def test_to_from_json_round_trip_with_explicit_governance_target() -> None:
    """The setdefault-fills-target test only covers default-fill;
    explicit target="governance" must also round-trip via JSON intact.
    """
    original = _sample(target="governance")
    rebuilt = Improvement.from_json(original.to_json())
    assert rebuilt.target == "governance"
    assert rebuilt == original


def test_from_json_rejects_malformed_json() -> None:
    """Malformed JSON should surface as JSONDecodeError, not be swallowed."""
    with pytest.raises(json.JSONDecodeError):
        Improvement.from_json("not json at all")


# ---------------------------------------------------------------------
# Filesystem round-trip
# ---------------------------------------------------------------------


def test_write_to_creates_file_at_expected_path(tmp_path: Path) -> None:
    imp = _sample()
    path = imp.write_to(tmp_path)
    assert path == tmp_path / "improvements" / f"{imp.id}.md"
    assert path.is_file()


def test_read_from_round_trips(tmp_path: Path) -> None:
    original = _sample()
    path = original.write_to(tmp_path)
    rebuilt = Improvement.read_from(path)
    assert rebuilt == original


def test_round_trip_preserves_empty_principle_ids(tmp_path: Path) -> None:
    original = _sample(principle_ids=[])
    path = original.write_to(tmp_path)
    text = path.read_text(encoding="utf-8")
    # The heading must be present (promotion_gate may pattern-match on it).
    assert "## Principle IDs cited" in text
    # Empty list -> no bullet items immediately under the heading.
    rebuilt = Improvement.read_from(path)
    assert rebuilt.principle_ids == []
    assert rebuilt == original


def test_round_trip_preserves_markdown_in_free_text_fields(tmp_path: Path) -> None:
    """description / expected_impact / concrete_change must round-trip byte-
    identically even when they contain markdown-shaped lines ("## Something",
    "# Title", "---"). Proposer (Sonnet 4.6) routinely emits prose that
    describes prompt edits and the prompt fragments themselves contain
    section headings -- without canonical-name-only boundary detection in
    _parse_body, the round-trip silently truncated these fields.
    """
    description_with_md = (
        "Critic prompt currently contains:\n"
        "## Holdout reminder\n"
        "Do not read coder transcript.\n"
        "\n"
        "# Title-shaped line in prose\n"
        "---\n"
        "Closing paragraph after a thematic-break line."
    )
    expected_impact_with_md = (
        "## Expected delta\nRejection rate falls.\n# Caveat\nMay regress accept rate by ~1%.\n---"
    )
    concrete_change_with_md = (
        "Prepend the following to critic.md:\n"
        "## Holdout reminder\n"
        "- never read coder.md\n"
        "# End of insert\n"
        "---"
    )
    original = _sample(
        description=description_with_md,
        expected_impact=expected_impact_with_md,
        concrete_change=concrete_change_with_md,
    )
    path = original.write_to(tmp_path)
    rebuilt = Improvement.read_from(path)
    assert rebuilt.description == description_with_md
    assert rebuilt.expected_impact == expected_impact_with_md
    assert rebuilt.concrete_change == concrete_change_with_md
    assert rebuilt == original


def test_round_trip_preserves_non_ascii_unicode(tmp_path: Path) -> None:
    """Non-ASCII characters (em-dash U+2014, section sign U+00A7) must
    round-trip exactly. Pinned because Windows default file encoding
    mojibakes UTF-8 silently; the code passes encoding="utf-8" everywhere
    and this test catches any future regression on that contract.
    """
    original = _sample(
        title="KDD-2 — holdout reminder",
        description="See § 4 of the critic prompt for the holdout clause.",
    )
    path = original.write_to(tmp_path)
    rebuilt = Improvement.read_from(path)
    assert rebuilt.title == "KDD-2 — holdout reminder"
    assert rebuilt.description == "See § 4 of the critic prompt for the holdout clause."
    assert rebuilt == original


# ---------------------------------------------------------------------
# File-format invariants
# ---------------------------------------------------------------------


def test_file_format_frontmatter_and_section_order(tmp_path: Path) -> None:
    imp = _sample()
    path = imp.write_to(tmp_path)
    text = path.read_text(encoding="utf-8")
    lines = text.splitlines()

    # Frontmatter is opened by '---' on line 0 and closed by '---' later.
    assert lines[0] == "---"
    closing_idx = lines.index("---", 1)
    assert closing_idx > 1

    # H1 must match title.
    h1_idx = next(i for i, ln in enumerate(lines) if ln.startswith("# "))
    assert lines[h1_idx] == f"# {imp.title}"

    # H2 sections appear in the documented order.
    h2_lines = [ln[3:] for ln in lines if ln.startswith("## ")]
    assert h2_lines == [
        "Rationale",
        "Expected impact",
        "Concrete change",
        "Files touched",
        "Principle IDs cited",
        "Outcome",
    ]


def test_file_format_outcome_section_is_empty_at_write_time(tmp_path: Path) -> None:
    imp = _sample()
    path = imp.write_to(tmp_path)
    text = path.read_text(encoding="utf-8")
    # The Outcome section is the last H2 and must be empty (promotion_gate
    # appends to it later). Body after '## Outcome' until EOF should be
    # only blank/whitespace.
    _, _, tail = text.partition("## Outcome")
    assert tail.strip() == ""


def test_read_from_rejects_missing_frontmatter(tmp_path: Path) -> None:
    bad = tmp_path / "bad.md"
    bad.write_text("# t\n\n## Rationale\n", encoding="utf-8")
    with pytest.raises(ValueError, match="missing opening '---'"):
        Improvement.read_from(bad)


def test_read_from_rejects_missing_section(tmp_path: Path) -> None:
    """If a section heading is missing the file is treated as truncated."""
    imp = _sample()
    path = imp.write_to(tmp_path)
    text = path.read_text(encoding="utf-8")
    # Drop the Outcome heading so read_from must complain.
    mutated = text.replace("## Outcome\n", "")
    path.write_text(mutated, encoding="utf-8")
    with pytest.raises(ValueError, match="missing required section '## Outcome'"):
        Improvement.read_from(path)


def test_read_from_rejects_missing_h1(tmp_path: Path) -> None:
    """A file with valid frontmatter and all section headings but no H1 line
    must raise ValueError -- the H1 carries the Improvement title and the
    Promoter / wiki renderer relies on it.
    """
    bad = tmp_path / "no_h1.md"
    body_sections = "\n\n".join(
        f"## {name}\n"
        for name in (
            "Rationale",
            "Expected impact",
            "Concrete change",
            "Files touched",
            "Principle IDs cited",
            "Outcome",
        )
    )
    bad.write_text(
        "---\n"
        "id: 01HZ7Q8X2YEXAMPLEULID9999\n"
        "rank: 1\n"
        "target: harness\n"
        "type: prompt_edit\n"
        "proposer_model_id: anthropic_cli/claude-sonnet-4-6\n"
        "autoresearch_iteration_id: 1\n"
        "ts: 2026-05-30T00:00:00+00:00\n"
        "---\n"
        "\n" + body_sections + "\n",
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="missing H1 title line"):
        Improvement.read_from(bad)


def test_read_from_rejects_invalid_target(tmp_path: Path) -> None:
    imp = _sample()
    path = imp.write_to(tmp_path)
    text = path.read_text(encoding="utf-8")
    mutated = text.replace("target: harness", "target: not-a-valid-target")
    path.write_text(mutated, encoding="utf-8")
    with pytest.raises(ValueError, match="frontmatter target must be"):
        Improvement.read_from(path)
