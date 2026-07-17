"""Tests for ``scripts.readiness_bench.labeled_set`` -- builder + DB reader."""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

import scripts.readiness_bench.labeled_set as labeled_set
from scripts.readiness_bench.labeled_set import (
    STATE_DB_ENV,
    _load_seed_case,
    build_labeled_set,
    canonical_cases,
    read_history_cases,
)

# Expected canonical labels (the v5/coder-30b scoring key, Investigation 01).
_CANONICAL_LABELS = {
    "ops": "TRACTABLE",
    "cli": "ENRICHABLE",
    "ui": "INTRACTABLE",
    "identity": "BLOCKED",
}

# The real state-DB DDL for the three tables the reader mines (mirrors
# src/void_furnace/state.py so the SELECTs hit real column names).
_SCHEMA = """
CREATE TABLE escalation_reasons (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    issue_number INTEGER NOT NULL,
    reason TEXT NOT NULL,
    recorded_at TEXT NOT NULL
);
CREATE TABLE triage_verdicts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    issue_number INTEGER NOT NULL,
    head_sha TEXT NOT NULL,
    bucket TEXT NOT NULL,
    confidence REAL NOT NULL,
    reasoning TEXT NOT NULL,
    proposed_action TEXT NOT NULL,
    recorded_at TEXT NOT NULL
);
CREATE TABLE label_transitions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    issue_number INTEGER NOT NULL,
    op TEXT NOT NULL CHECK(op IN ('add', 'remove')),
    label TEXT NOT NULL,
    role TEXT,
    run_id TEXT,
    transitioned_at TEXT NOT NULL
);
"""


def _make_state_db(path: Path) -> None:
    """Build a tiny state DB exercising all three derivation branches."""
    conn = sqlite3.connect(str(path))
    try:
        conn.executescript(_SCHEMA)
        # 501: escalated on a non-dependency ceiling -> INTRACTABLE.
        conn.execute(
            "INSERT INTO escalation_reasons(issue_number, reason, recorded_at) VALUES (?, ?, ?)",
            (501, "convergence ceiling hit after 8 fix attempts", "2026-07-01T00:00:00Z"),
        )
        # 502: escalated because it depends on unmerged work -> BLOCKED.
        conn.execute(
            "INSERT INTO escalation_reasons(issue_number, reason, recorded_at) VALUES (?, ?, ?)",
            (502, "issue depends on unmerged dependency #3 (ui)", "2026-07-01T01:00:00Z"),
        )
        # 503: triage said the escalation was a false_reject + got approved -> TRACTABLE.
        conn.execute(
            "INSERT INTO triage_verdicts(issue_number, head_sha, bucket, confidence, "
            "reasoning, proposed_action, recorded_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (
                503,
                "abc1234",
                "false_reject",
                0.9,
                "was actually fine",
                "reseed",
                "2026-07-01T02:00:00Z",
            ),
        )
        conn.execute(
            "INSERT INTO label_transitions(issue_number, op, label, role, run_id, "
            "transitioned_at) VALUES (?, ?, ?, ?, ?, ?)",
            (503, "add", "factory:approved", "validator", None, "2026-07-01T02:05:00Z"),
        )
        conn.commit()
    finally:
        conn.close()


def test_canonical_cases_have_correct_labels() -> None:
    cases = canonical_cases()
    assert {c.case_id for c in cases} == set(_CANONICAL_LABELS)
    for case in cases:
        assert case.ground_truth == _CANONICAL_LABELS[case.case_id]


def test_canonical_cases_load_from_seed_files() -> None:
    by_id = {c.case_id: c for c in canonical_cases()}
    # The seed files exist in this repo, so source points at them (not fallback).
    assert by_id["ops"].source == "seed-issues/01-ops.md"
    assert "streamlit" in by_id["ui"].spec_text.lower()


def test_build_labeled_set_returns_four_canonical_plus_authored() -> None:
    cases = build_labeled_set(include_authored=True)
    ids = [c.case_id for c in cases]
    for canonical_id in _CANONICAL_LABELS:
        assert canonical_id in ids
    # 4 canonical + 4 authored (no DB on the build host).
    assert len(cases) == 8
    authored = [c for c in cases if c.source == "authored"]
    assert len(authored) == 4
    assert {c.ground_truth for c in authored} == {
        "TRACTABLE",
        "ENRICHABLE",
        "INTRACTABLE",
        "BLOCKED",
    }


def test_build_labeled_set_can_exclude_authored() -> None:
    cases = build_labeled_set(include_authored=False)
    assert len(cases) == 4  # canonical only (DB absent here)


def test_read_history_cases_missing_db_returns_empty() -> None:
    assert read_history_cases("/nonexistent/path/to/state.db") == []


def test_read_history_cases_parses_real_schema(tmp_path: Path) -> None:
    db = tmp_path / "state.db"
    _make_state_db(db)
    cases = read_history_cases(db)
    by_id = {c.case_id: c for c in cases}
    assert set(by_id) == {"history-501", "history-502", "history-503"}
    assert by_id["history-501"].ground_truth == "INTRACTABLE"
    assert by_id["history-502"].ground_truth == "BLOCKED"
    assert by_id["history-503"].ground_truth == "TRACTABLE"
    # DB-derived specs are clearly marked as history-derived, not the real body.
    assert "history-derived" in by_id["history-501"].spec_text
    assert by_id["history-502"].source.startswith("state-db:")


def test_read_history_cases_respects_env_var(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db = tmp_path / "state.db"
    _make_state_db(db)
    monkeypatch.setenv(STATE_DB_ENV, str(db))
    cases = read_history_cases(None)
    assert {c.case_id for c in cases} == {"history-501", "history-502", "history-503"}


def test_read_history_cases_corrupt_db_degrades(tmp_path: Path) -> None:
    # A file that exists but is not a valid sqlite DB must degrade to [], not raise.
    junk = tmp_path / "state.db"
    junk.write_text("this is not a database", encoding="utf-8")
    assert read_history_cases(junk) == []


def test_load_seed_case_non_utf8_seed_falls_back(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A seed file that EXISTS but is not valid UTF-8 raises UnicodeDecodeError
    # (a ValueError subclass, NOT an OSError) out of read_text. The loader must
    # fall back to the inline spec -- honoring the degrade-gracefully contract --
    # rather than crashing the offline build.
    monkeypatch.setattr(labeled_set, "_SEED_DIR", tmp_path)
    (tmp_path / "01-ops.md").write_bytes(b"\xff\xfe not valid utf-8 \xff")
    case = _load_seed_case("ops", "01-ops.md", "TRACTABLE", "INLINE FALLBACK SPEC")
    assert case.spec_text == "INLINE FALLBACK SPEC"
    assert case.ground_truth == "TRACTABLE"
    assert "inline-fallback" in case.source


def test_canonical_cases_survive_non_utf8_seed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The same fallback, proven through the public canonical_cases() path: a
    # non-UTF-8 seed dir must not raise out of the full builder.
    monkeypatch.setattr(labeled_set, "_SEED_DIR", tmp_path)
    (tmp_path / "01-ops.md").write_bytes(b"\xff\xfe\x00 bad bytes")
    cases = canonical_cases()
    by_id = {c.case_id: c for c in cases}
    assert len(cases) == 4  # never raises; all four cases still produced
    assert by_id["ops"].source.startswith("inline-fallback")


def test_build_labeled_set_includes_history_when_db_present(tmp_path: Path) -> None:
    db = tmp_path / "state.db"
    _make_state_db(db)
    cases = build_labeled_set(db_path=db, include_authored=True)
    # 4 canonical + 4 authored + 3 history.
    assert len(cases) == 11
    assert any(c.case_id == "history-502" for c in cases)
