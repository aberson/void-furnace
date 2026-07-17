"""Labeled-set builder for the readiness judge-bench (Phase RG Step 1-prep).

Assembles the ground-truth dataset the candidate feasibility judges are scored
against. Three sources, combined by :func:`build_labeled_set`:

1. The 4 CANONICAL v5/coder-30b archetypes (Investigation 01 § "Ground-truth
   labels") -- the scoring key, returned ALWAYS. Each case's ``spec_text`` is
   loaded from its calc seed file (``seed-issues/NN-*.md``) when present, with
   a faithful short inline fallback + a ``source`` note otherwise.
2. A handful of AUTHORED specs spanning the difficulty classes
   (clearly-tractable / enrichable / intractable / dependency-blocked), each
   with a hand-assigned ground truth. Optional (``include_authored``).
3. DB-derived cases mined from the factory's escalation history
   (:func:`read_history_cases`). The state DB is ABSENT on the Windows build
   host, so this degrades to an empty list -- it only contributes on the
   substrate.

Nothing here reads coder transcripts or run dirs (the holdout boundary): the
canonical + authored specs are the issue text, and the DB reader mines only
escalation-outcome tables, never role stdout.
"""

from __future__ import annotations

import os
import sqlite3
from dataclasses import dataclass
from pathlib import Path

from scripts.readiness_bench.verdict import ReadinessBucket

# Repo root = three levels up from this file (scripts/readiness_bench/x.py).
_REPO_ROOT = Path(__file__).resolve().parent.parent.parent
_SEED_DIR = _REPO_ROOT / "seed-issues"

#: Default production state-DB path (absent on the Windows build host).
DEFAULT_STATE_DB = Path("/var/lib/void_furnace/state/state.db")

#: Env var that overrides the default state-DB path.
STATE_DB_ENV = "VF_STATE_DB"


@dataclass(frozen=True)
class ReadinessCase:
    """One labeled benchmark case.

    Attributes:
        case_id: Stable short id (e.g. ``"ops"``, ``"authored-enrichable"``,
            ``"history-501"``).
        spec_text: The issue spec the judge classifies. For canonical cases
            this is the calc seed body; for DB cases it is a history-derived
            summary (the DB does not store the original issue body).
        ground_truth: The correct :data:`ReadinessBucket`.
        source: Provenance string (seed-file path, ``"authored"``, or
            ``"state-db:...#issue-N"``); also records any fallback.
    """

    case_id: str
    spec_text: str
    ground_truth: ReadinessBucket
    source: str


# --------------------------------------------------------------------- #
# (1) Canonical cases -- the 4 v5/coder-30b ground-truth archetypes.
# --------------------------------------------------------------------- #

# (case_id, seed filename, ground_truth, inline fallback spec). The fallback
# is a faithful short restatement used ONLY when the seed file is missing.
_CANONICAL: tuple[tuple[str, str, ReadinessBucket, str], ...] = (
    (
        "ops",
        "01-ops.md",
        "TRACTABLE",
        "Implement src/void_furnace_calc/ops.py: four pure Decimal functions "
        "add/subtract/multiply/divide with fully-annotated signatures "
        "`def add(a: Numeric, b: Numeric) -> Decimal: ...`. Sole producer of math.",
    ),
    (
        "cli",
        "02-cli.md",
        "ENRICHABLE",
        "Add an argparse CLI dispatcher + `python -m void_furnace_calc` entry that "
        "binds the ops functions by identity. Depends on Issue 1 (ops) merged first. "
        "Acceptance: all six gates pass.",
    ),
    (
        "ui",
        "03-ui.md",
        "INTRACTABLE",
        "Add a single-surface Streamlit calculator at src/void_furnace_calc/ui.py: "
        "display + digit keypad + four op buttons + `=` + `C`, state in "
        "st.session_state, errors rendered in the display.",
    ),
    (
        "identity",
        "04-hi5-identity.md",
        "BLOCKED",
        "Add tests/test_hi5_identity.py asserting `cli.add is ops.add` and "
        "`ui.add is ops.add` (identity binding). Imports cli, ops, ui. Depends on "
        "Issues 1, 2, and 3 merged first; test-only, no production changes.",
    ),
)


def _load_seed_case(
    case_id: str, seed_name: str, ground_truth: ReadinessBucket, fallback: str
) -> ReadinessCase:
    """Load one canonical case, preferring the seed file, else the fallback."""
    seed_path = _SEED_DIR / seed_name
    try:
        spec_text = seed_path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        # OSError: missing / unreadable file. UnicodeDecodeError (a ValueError
        # subclass, NOT an OSError): a seed file that exists but is not valid
        # UTF-8. Both fall back to the inline spec so a bad seed never crashes
        # the offline build -- honoring this module's degrade-gracefully contract.
        return ReadinessCase(
            case_id=case_id,
            spec_text=fallback,
            ground_truth=ground_truth,
            source=f"inline-fallback (seed {seed_name} not usable at {seed_path})",
        )
    return ReadinessCase(
        case_id=case_id,
        spec_text=spec_text,
        ground_truth=ground_truth,
        source=f"seed-issues/{seed_name}",
    )


def canonical_cases() -> list[ReadinessCase]:
    """The 4 v5/coder-30b ground-truth archetypes (the scoring key), always."""
    return [_load_seed_case(cid, name, gt, fb) for cid, name, gt, fb in _CANONICAL]


# --------------------------------------------------------------------- #
# (2) Authored cases -- >= 4 specs across the difficulty classes.
# --------------------------------------------------------------------- #

_AUTHORED: tuple[tuple[str, ReadinessBucket, str], ...] = (
    (
        "authored-tractable",
        "TRACTABLE",
        "Add src/void_furnace_calc/textutil.py with a pure function "
        "`def normalize_whitespace(text: str) -> str:` that collapses runs of "
        "whitespace to a single space and strips the ends. No I/O, no globals. "
        "Every function must be fully type-annotated for mypy strict (parameters "
        "and return types). Add tests in tests/test_textutil.py.",
    ),
    (
        "authored-enrichable",
        "ENRICHABLE",
        "Add src/void_furnace_calc/rounding.py with a helper that rounds a Decimal "
        "to a given number of places using banker's rounding, so ops results can be "
        "shown at a fixed precision. Add tests. All six gates must pass.",
    ),
    (
        "authored-intractable",
        "INTRACTABLE",
        "Build a second Streamlit page src/void_furnace_calc/history_ui.py that "
        "renders a scrollable history of previous calculations using "
        "st.session_state, a clear-history button, and live-updating charts. Wire it "
        "into the existing Streamlit app. Add AppTest coverage.",
    ),
    (
        "authored-blocked",
        "BLOCKED",
        "Add an integration test tests/test_end_to_end.py that imports the ops module "
        "and the ui surface and asserts they bind the same functions by identity. "
        "Depends on the ops and ui issues, which are not yet merged; it is test-only "
        "and cannot run until those land.",
    ),
)


def authored_cases() -> list[ReadinessCase]:
    """Hand-authored specs spanning the four difficulty classes."""
    return [
        ReadinessCase(case_id=cid, spec_text=spec, ground_truth=gt, source="authored")
        for cid, gt, spec in _AUTHORED
    ]


# --------------------------------------------------------------------- #
# (3) State-DB reader -- mine escalation history into labeled cases.
# --------------------------------------------------------------------- #

# Dependency-block keywords in escalation-reason text -> BLOCKED.
_DEP_KEYWORDS: tuple[str, ...] = ("depend", "unmerged", "blocked", "block on", "not yet merged")


def _resolve_db_path(db_path: str | Path | None) -> Path:
    """Resolve the state-DB path: explicit arg > ``$VF_STATE_DB`` > default."""
    if db_path is not None:
        return Path(db_path)
    env_val = os.environ.get(STATE_DB_ENV)
    if env_val:
        return Path(env_val)
    return DEFAULT_STATE_DB


def _table_exists(conn: sqlite3.Connection, name: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (name,)
    ).fetchone()
    return row is not None


def _candidate_issues(conn: sqlite3.Connection) -> list[int]:
    """Issue numbers appearing in the escalation history (reasons + triage)."""
    issues: set[int] = set()
    if _table_exists(conn, "escalation_reasons"):
        for (num,) in conn.execute("SELECT DISTINCT issue_number FROM escalation_reasons"):
            issues.add(int(num))
    if _table_exists(conn, "triage_verdicts"):
        for (num,) in conn.execute("SELECT DISTINCT issue_number FROM triage_verdicts"):
            issues.add(int(num))
    return sorted(issues)


def _reasons_for(conn: sqlite3.Connection, issue: int) -> list[str]:
    if not _table_exists(conn, "escalation_reasons"):
        return []
    rows = conn.execute(
        "SELECT reason FROM escalation_reasons WHERE issue_number = ? ORDER BY recorded_at",
        (issue,),
    ).fetchall()
    return [str(r[0]) for r in rows]


def _latest_triage_bucket(conn: sqlite3.Connection, issue: int) -> str | None:
    if not _table_exists(conn, "triage_verdicts"):
        return None
    row = conn.execute(
        "SELECT bucket FROM triage_verdicts WHERE issue_number = ? "
        "ORDER BY recorded_at DESC LIMIT 1",
        (issue,),
    ).fetchone()
    return str(row[0]) if row is not None else None


def _added_labels(conn: sqlite3.Connection, issue: int) -> set[str]:
    if not _table_exists(conn, "label_transitions"):
        return set()
    rows = conn.execute(
        "SELECT label FROM label_transitions WHERE issue_number = ? AND op = 'add'",
        (issue,),
    ).fetchall()
    return {str(r[0]) for r in rows}


def _derive_history_bucket(
    reasons: list[str], triage_bucket: str | None, added_labels: set[str]
) -> ReadinessBucket:
    """Coarse, documented mapping from escalation history to a readiness bucket.

    This is intentionally simple -- Investigation 01 warns the DB-derived
    labels are noisy and pre-v5 history conflates runtimes, so an operator
    should refine these before treating them as ground truth. Precedence:

    1. A dependency keyword in an escalation reason -> BLOCKED.
    2. ``factory:approved`` was ever added (a mergeable PR was produced) or
       triage classed the escalation ``false_reject`` (the work was fine)
       -> TRACTABLE.
    3. triage ``mis_scope`` -> BLOCKED; triage ``genuine`` -> INTRACTABLE.
    4. Any escalation reason at all, or ``factory:needs-human`` -> INTRACTABLE.
    5. Otherwise -> INTRACTABLE (the conservative fail-toward-escalate default).
    """
    joined = " ".join(reasons).lower()
    if any(k in joined for k in _DEP_KEYWORDS):
        return "BLOCKED"
    labels_lower = {lbl.strip().lower() for lbl in added_labels}
    if "factory:approved" in labels_lower or triage_bucket == "false_reject":
        return "TRACTABLE"
    if triage_bucket == "mis_scope":
        return "BLOCKED"
    if triage_bucket == "genuine":
        return "INTRACTABLE"
    if reasons or "factory:needs-human" in labels_lower:
        return "INTRACTABLE"
    return "INTRACTABLE"


def _synthesize_spec(issue: int, reasons: list[str], triage_bucket: str | None) -> str:
    """Build a compact, clearly-labeled history-derived spec signal.

    The state DB does not store the original issue body (that lives on
    GitHub), so the DB-derived ``spec_text`` is a summary of the escalation
    signal, explicitly marked as history-derived so a bench operator knows to
    replace it with the real issue body before scoring an LLM judge on it.
    """
    reason_block = "; ".join(reasons) if reasons else "(no recorded escalation reasons)"
    triage_note = f"latest triage bucket: {triage_bucket}" if triage_bucket else "no triage verdict"
    return (
        f"[history-derived signal for calc issue #{issue} -- replace with the real "
        f"issue body before scoring an LLM judge]\n"
        f"escalation reasons: {reason_block}\n"
        f"{triage_note}"
    )


def read_history_cases(db_path: str | Path | None = None) -> list[ReadinessCase]:
    """Mine additional labeled cases from the factory's escalation history.

    Reads ``escalation_reasons`` / ``triage_verdicts`` / ``label_transitions``
    (the real state-DB schema) for issues that appear in the escalation
    history, and derives a coarse readiness label per issue
    (:func:`_derive_history_bucket`).

    Degrades gracefully: returns ``[]`` when the DB file does not exist, when
    the path is unset, or on ANY sqlite error (a corrupt or schema-mismatched
    DB) -- it never raises. The DB is absent on the Windows build host, so
    this returns ``[]`` there and only contributes on the substrate.

    Args:
        db_path: Explicit DB path; else ``$VF_STATE_DB``; else
            :data:`DEFAULT_STATE_DB`.
    """
    path = _resolve_db_path(db_path)
    if not path.exists():
        return []
    try:
        # exists() above guards accidental creation; we only issue SELECTs, so
        # a plain connect is effectively read-only and avoids the Windows
        # ``file:`` URI drive-letter pitfall of uri=ro mode.
        conn = sqlite3.connect(str(path))
    except sqlite3.Error:
        return []
    try:
        cases: list[ReadinessCase] = []
        for issue in _candidate_issues(conn):
            reasons = _reasons_for(conn, issue)
            triage_bucket = _latest_triage_bucket(conn, issue)
            added_labels = _added_labels(conn, issue)
            bucket = _derive_history_bucket(reasons, triage_bucket, added_labels)
            cases.append(
                ReadinessCase(
                    case_id=f"history-{issue}",
                    spec_text=_synthesize_spec(issue, reasons, triage_bucket),
                    ground_truth=bucket,
                    source=f"state-db:{path.name}#issue-{issue}",
                )
            )
        return cases
    except sqlite3.Error:
        # A schema-mismatched or corrupt DB must degrade to [], not crash.
        return []
    finally:
        conn.close()


# --------------------------------------------------------------------- #
# Top-level builder.
# --------------------------------------------------------------------- #


def build_labeled_set(
    db_path: str | Path | None = None, include_authored: bool = True
) -> list[ReadinessCase]:
    """Assemble the full labeled set.

    Returns the 4 canonical cases ALWAYS, plus the authored cases (when
    ``include_authored``), plus any DB-derived cases (when the state DB is
    reachable; empty otherwise).
    """
    cases = canonical_cases()
    if include_authored:
        cases.extend(authored_cases())
    cases.extend(read_history_cases(db_path))
    return cases
