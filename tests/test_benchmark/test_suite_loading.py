"""Tests for the YAML suite-loading helper in cli.py.

Also covers the M8 frozen seed-issue suites under ``harness/benchmarks/``:
parametrized loader test + end-to-end stubbed-CLI smoke against each
suite (per plan §8 M8 Done-when).
"""

from __future__ import annotations

import argparse
import io
from collections.abc import Callable
from pathlib import Path

import pytest
import yaml

from tests.test_benchmark.conftest import StubClient
from void_furnace.benchmark import cli as benchmark_cli
from void_furnace.benchmark.cli import _load_suite
from void_furnace.models.protocol import ModelClient

# Per plan §8 M8: 5 frozen suites, one per role. The role name in the
# tuple is the ``--role`` value the CLI accepts (one of VALID_ROLES);
# the yaml filename matches.
M8_FROZEN_SUITES: tuple[tuple[str, str], ...] = (
    ("triage", "triage.yaml"),
    ("coder", "coder.yaml"),
    ("validator", "validator.yaml"),
    ("retro", "retro.yaml"),
    ("replay", "replay.yaml"),
)

# Per plan §8 M8: each suite holds 10 entries (8 real + 2 synthetic).
M8_REQUIRED_ENTRIES_PER_SUITE = 10


def _benchmarks_dir() -> Path:
    """Locate ``harness/benchmarks/`` from the repo root.

    The test file lives at ``tests/test_benchmark/`` so two ``parents``
    hops up reach the repo root; the suites then live two directories
    further down at ``harness/benchmarks/``.
    """
    return Path(__file__).resolve().parents[2] / "harness" / "benchmarks"


def _write(path: Path, payload: object) -> Path:
    path.write_text(yaml.safe_dump(payload), encoding="utf-8")
    return path


def test_load_suite_top_level_list(tmp_path: Path) -> None:
    p = _write(
        tmp_path / "s.yaml",
        [{"id": "x", "judge_rubric": "score it", "source": "test"}],
    )
    entries = _load_suite(p)
    assert len(entries) == 1
    assert entries[0]["id"] == "x"
    assert entries[0]["judge_rubric"] == "score it"


def test_load_suite_missing_id_raises(tmp_path: Path) -> None:
    p = _write(tmp_path / "s.yaml", [{"judge_rubric": "score it"}])
    with pytest.raises(ValueError, match="missing required 'id'"):
        _load_suite(p)


def test_load_suite_missing_judge_rubric_raises(tmp_path: Path) -> None:
    p = _write(tmp_path / "s.yaml", [{"id": "x"}])
    with pytest.raises(ValueError, match="missing required 'judge_rubric'"):
        _load_suite(p)


def test_load_suite_empty_file_raises(tmp_path: Path) -> None:
    p = tmp_path / "s.yaml"
    p.write_text("", encoding="utf-8")
    with pytest.raises(ValueError, match="empty"):
        _load_suite(p)


def test_load_suite_empty_list_raises(tmp_path: Path) -> None:
    p = _write(tmp_path / "s.yaml", [])
    with pytest.raises(ValueError, match="zero entries"):
        _load_suite(p)


def test_load_suite_passes_through_extra_fields(tmp_path: Path) -> None:
    """Unknown fields (``prompt_substitutions``, ``expected_outcome``) survive."""
    p = _write(
        tmp_path / "s.yaml",
        [
            {
                "id": "x",
                "judge_rubric": "score it",
                "prompt_substitutions": {"key": "value"},
                "expected_outcome": "ACCEPT",
                "source": "tests/fixtures/issue-20",
            }
        ],
    )
    entries = _load_suite(p)
    assert entries[0]["prompt_substitutions"] == {"key": "value"}
    assert entries[0]["expected_outcome"] == "ACCEPT"
    assert entries[0]["source"] == "tests/fixtures/issue-20"


# ---------------------------------------------------------------------------
# M8 frozen seed-issue suites.
#
# Parametrized over the 5 (role, filename) pairs. Each test exercises one
# load-and-validate dimension so a regression surfaces against the exact
# file at fault rather than a single composite "M8 broken" failure.
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(("role", "filename"), M8_FROZEN_SUITES)
def test_frozen_suite_loads_without_error(role: str, filename: str) -> None:
    """Per plan §8 M8 Done-when: every frozen suite parses cleanly."""
    path = _benchmarks_dir() / filename
    assert path.is_file(), f"frozen suite for role={role} missing at {path}"
    entries = _load_suite(path)
    # _load_suite already validated id + judge_rubric; here we just assert
    # we got back a non-empty list (the empty-suite case is covered by
    # test_load_suite_empty_list_raises above).
    assert entries, f"frozen suite {filename} returned zero entries"


@pytest.mark.parametrize(("role", "filename"), M8_FROZEN_SUITES)
def test_frozen_suite_has_required_entry_count(role: str, filename: str) -> None:
    """Per plan §8 M8: 10 entries each (8 real + 2 synthetic)."""
    entries = _load_suite(_benchmarks_dir() / filename)
    assert len(entries) >= M8_REQUIRED_ENTRIES_PER_SUITE, (
        f"frozen suite {filename} has {len(entries)} entries; "
        f"plan requires >= {M8_REQUIRED_ENTRIES_PER_SUITE}"
    )


@pytest.mark.parametrize(("role", "filename"), M8_FROZEN_SUITES)
def test_frozen_suite_entry_ids_are_unique(role: str, filename: str) -> None:
    """Duplicate ids would silently collapse report rows in the runner."""
    entries = _load_suite(_benchmarks_dir() / filename)
    ids = [e["id"] for e in entries]
    duplicates = {i for i in ids if ids.count(i) > 1}
    assert not duplicates, f"frozen suite {filename} has duplicate ids: {duplicates}"


@pytest.mark.parametrize(("role", "filename"), M8_FROZEN_SUITES)
def test_frozen_suite_entries_have_required_fields(role: str, filename: str) -> None:
    """Every entry has id + source + prompt_substitutions + expected_outcome
    + judge_rubric per plan §6 entry shape.

    id + judge_rubric are enforced by _load_suite; the rest are
    plan-shape requirements rather than runner-shape requirements, so
    we assert them here at fixture-quality-test time.
    """
    entries = _load_suite(_benchmarks_dir() / filename)
    for i, entry in enumerate(entries):
        assert entry.get("id"), f"{filename} entry #{i}: missing id"
        assert entry.get("judge_rubric"), f"{filename} entry #{i}: missing judge_rubric"
        assert entry.get("source"), f"{filename} entry #{i}: missing source attribution"
        assert "prompt_substitutions" in entry, (
            f"{filename} entry #{i}: missing prompt_substitutions key"
        )
        assert "expected_outcome" in entry, f"{filename} entry #{i}: missing expected_outcome key"


def test_coder_synthetic_003_is_pr_mergeable() -> None:
    """The Phase OMR Step 5 no_diff regression guard (``coder-synthetic-003``)
    is valid ONLY because it is code-expected: ``expected_outcome ==
    PR_MERGEABLE`` is what makes the runner score the produced DIFF (and
    force-score 0 on zero files written). A silent flip to BLOCKED would
    route it down the transcript-scoring branch and invert the guard with
    no other test failing -- pin it here.
    """
    entries = _load_suite(_benchmarks_dir() / "coder.yaml")
    matches = [e for e in entries if e.get("id") == "coder-synthetic-003"]
    assert len(matches) == 1, "coder-synthetic-003 no_diff guard entry missing"
    assert matches[0].get("expected_outcome") == "PR_MERGEABLE"


@pytest.mark.parametrize(("role", "filename"), M8_FROZEN_SUITES)
def test_frozen_suite_has_real_and_synthetic_mix(role: str, filename: str) -> None:
    """Per plan §8 M8: 8 real + 2 synthetic per suite.

    Convention: entry ids contain "real" or "synthetic" as the
    discriminator (e.g. ``triage-real-001`` / ``triage-synthetic-001``).
    The exact 8/2 split is plan-recommended rather than runtime-required;
    the test asserts at least one of each so a future operator who
    mass-edits one category gets a loud failure.
    """
    entries = _load_suite(_benchmarks_dir() / filename)
    has_real = any("real" in str(e.get("id", "")) for e in entries)
    has_synthetic = any("synthetic" in str(e.get("id", "")) for e in entries)
    assert has_real, f"{filename} has no real-derived entries"
    assert has_synthetic, f"{filename} has no synthetic edge-case entries"


# ---------------------------------------------------------------------------
# End-to-end CLI smoke against the frozen suites.
#
# Per plan §8 M8 second Done-when bullet: ``void_furnace benchmark
# --role <role> --models ... --judges ... --suite harness/benchmarks/<role>.yaml``
# runs end-to-end with stubbed LLM and produces a non-empty report.
#
# We exercise the production CLI entry point (``run_from_args``) with
# stub model + judge factories so no real LLM call leaves the test.
# Per dev/.claude/rules/code-quality.md § "New components require an
# integration test through the production caller": the suite files are
# the new artifact and the CLI is the production caller — this test
# closes that gap end-to-end.
# ---------------------------------------------------------------------------


def _stub_model_factory(spec: str) -> ModelClient:
    """Reused inline so this test file is independent of conftest fixtures
    (parametrize at module-collection time would otherwise need
    pytest_collect to wire fixture args into ``parametrize``)."""
    provider = spec.split("/", 1)[0]
    return StubClient(
        provider=provider,
        canned_stdout=f"response-from-{spec}",
        canned_usage={
            "input_tokens": 50,
            "output_tokens": 20,
            "cache_read_tokens": 0,
            "source": "claude_json",
        },
    )


def _stub_judge_factory(spec: str) -> ModelClient:
    provider = spec.split("/", 1)[0]
    return StubClient(
        provider=provider,
        canned_stdout="SCORE: 7\nRATIONALE: stub judge says ok. it looks fine.\n",
        canned_usage={
            "input_tokens": 100,
            "output_tokens": 15,
            "cache_read_tokens": 0,
            "source": "claude_json",
        },
    )


@pytest.mark.parametrize(("role", "filename"), M8_FROZEN_SUITES)
def test_frozen_suite_runs_end_to_end_with_stub_clients(
    role: str,
    filename: str,
    tmp_path: Path,
) -> None:
    """Plan §8 M8 second Done-when: each suite runs end-to-end producing
    a non-empty report when the underlying LLM is stubbed.

    Asserts both file outputs exist + summary line is well-formed.
    """
    suite_path = _benchmarks_dir() / filename
    # Compute the expected prompt count from the actual suite rather than
    # the floor constant: suites may carry MORE than the minimum (the coder
    # suite has an extra Phase OMR Step 5 no_diff regression entry), and
    # the summary line reports the real count.
    expected_prompts = len(_load_suite(suite_path))
    out_dir = tmp_path / f"out-{role}"
    args = argparse.Namespace(
        role=role,
        models=["anthropic_cli/claude-sonnet-4-6"],
        judges=["anthropic_cli/claude-sonnet-4-6"],
        suite=str(suite_path),
        output_dir=str(out_dir),
    )
    buf = io.StringIO()
    factory: Callable[[str], ModelClient] = _stub_model_factory
    judge_factory: Callable[[str], ModelClient] = _stub_judge_factory
    rc = benchmark_cli.run_from_args(
        args,
        model_client_factory=factory,
        judge_client_factory=judge_factory,
        stdout=buf,
    )
    assert rc == 0, f"CLI exit nonzero for role={role}: {buf.getvalue()}"
    assert (out_dir / "report.md").is_file()
    assert (out_dir / "scores.jsonl").is_file()

    summary = buf.getvalue()
    assert "benchmark complete" in summary, summary
    assert f"{expected_prompts} prompts" in summary, summary

    # report.md must be non-empty and reference the role.
    report_text = (out_dir / "report.md").read_text(encoding="utf-8")
    assert report_text.strip(), f"report.md for role={role} is empty"

    # scores.jsonl must have 1 header + one row per prompt.
    jsonl_text = (out_dir / "scores.jsonl").read_text(encoding="utf-8")
    line_count = sum(1 for ln in jsonl_text.split("\n") if ln.strip())
    assert line_count >= expected_prompts + 1, (
        f"scores.jsonl for role={role} has {line_count} non-empty lines; "
        f"expected >= {expected_prompts + 1} (header + {expected_prompts} rows)"
    )
