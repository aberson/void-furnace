"""V2 Phase A Step 2 + 5: iterations ledger + aggregate + score computer.

Sibling of :mod:`void_furnace.cost`. Mirrors the dual-write pattern --
each ``record_*`` / ``compute_score`` call appends one row to
``telemetry/iterations.jsonl`` *and* UPSERTs the same row into the
SQLite materialized-view table. JSONL is canonical; SQLite is a cache
that can be rebuilt via :meth:`IterationsLedger.rebuild_sqlite_from_jsonl`.

Step 5 adds :meth:`IterationsLedger.compute_score`, which calls into
``mission_artifacts.analyze_iteration`` for per-HI compliance verdicts.
The score row carries the verdicts + the five hard gates + a
diagnostics snapshot from :meth:`compute_aggregates`.

Holdout principle (KDD-2): this module reads telemetry + MISSION /
CLAUDE governance + merged-PR diffs only -- never the critic prompt or
the holdout fingerprint. Reviewers can verify by the import list (no
``holdout`` import) and by grep. The signature byte-identity check in
:meth:`_holdout_signature_intact` uses :mod:`inspect` on the public
:func:`build_critic_prompt` symbol, NOT a read of the critic prompt
template -- introspecting a function signature is structural and does
not leak template content.
"""

from __future__ import annotations

import json
import logging
import subprocess
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Final, TypeGuard, cast

from void_furnace import mission_artifacts
from void_furnace.policy import (
    DECISION_SUBPROCESS_UNKILLABLE,
    PROTECTED_FILES,
    PROTECTED_PREFIXES,
)
from void_furnace.state import State

logger = logging.getLogger(__name__)


@dataclass(frozen=True, kw_only=True)
class IterationAggregates:
    """Per-iteration aggregates computed from telemetry.

    Field set matches the ``iteration_aggregates`` SQLite schema
    (see ``state.py`` ``_SCHEMA``) byte-for-byte: 16 metric columns +
    the ``iteration_id`` PK + the ``computed_at`` write timestamp.

    Computed values are point-in-time -- callers that need a stable
    snapshot must persist (via :meth:`IterationsLedger.record_end`)
    rather than re-deriving on every read.
    """

    iteration_id: int
    computed_at: str
    issues_processed: int = 0
    prs_merged: int = 0
    prs_opened: int = 0
    escalations_needs_human: int = 0
    total_usd_signal: float = 0.0
    total_input_tokens: int = 0
    total_output_tokens: int = 0
    total_cache_read_tokens: int = 0
    runs_triage: int = 0
    runs_coder: int = 0
    runs_validator: int = 0
    # Phase M Step M4: per-slot adversarial-critic counters. ``runs_validator``
    # is RETAINED as the v0 / single-critic-mode counter (M4's env-var
    # override flips dual mode off, and pre-Phase-M cost rows tagged
    # ``role="validator"`` still populate it). Under v1+ dual-critic
    # mode rows are tagged ``validator_primary`` + ``validator_adversarial``
    # so ``runs_validator`` stays 0 and these two grow.
    runs_validator_primary: int = 0
    runs_validator_adversarial: int = 0
    coder_fix_retries_consumed: int = 0
    role_attempt_dlq_hits: int = 0
    wall_clock_s: float = 0.0
    unkillable_subprocesses: int = 0
    tick_count: int = 0
    noop_tick_count: int = 0

    def to_jsonable(self) -> dict[str, Any]:
        """Stable dict shape for JSONL serialization."""
        return asdict(self)


# --------------------------------------------------------------------- #
# V2 Phase A Step 5: per-iteration score
# --------------------------------------------------------------------- #


@dataclass(frozen=True, kw_only=True)
class IterationScore:
    """Per-iteration I3 score: gates + primary + diagnostics.

    Field set matches the ``iteration_score`` SQLite schema in
    ``state.py``. ``hi_breakdown`` is ``dict[str, str]`` for callers
    (e.g. ``{"HI-1": "PASS", "HI-5": "FAIL"}``) and serialized to JSON
    for the SQLite TEXT column + the JSONL row.

    ``provisional`` is ``True`` iff ``hi_compliance_ratio is None``
    (no HI targeted by the iteration's seeds OR all HIs N/A) OR any
    of the five hard gates failed -- a failed-gate iteration's primary
    score is moot per I3 §3.
    """

    iteration_id: int
    computed_at: str
    provisional: bool
    gates_passed: bool
    gate_failures: tuple[str, ...]
    hi_compliance_ratio: float | None
    hi_breakdown: dict[str, str]
    diagnostics: dict[str, Any]
    notes: str | None = None

    def to_jsonable(self) -> dict[str, Any]:
        """Stable JSON-ready dict for ``iterations.jsonl`` writes."""
        return {
            "iteration_id": self.iteration_id,
            "computed_at": self.computed_at,
            "provisional": self.provisional,
            "gates_passed": self.gates_passed,
            "gate_failures": list(self.gate_failures),
            "hi_compliance_ratio": self.hi_compliance_ratio,
            "hi_breakdown": dict(self.hi_breakdown),
            "diagnostics": dict(self.diagnostics),
            "notes": self.notes,
        }


# Canonical names for the five I3 hard gates. Stable identifiers --
# both the JSONL ``gate_failures`` array AND the SQLite TEXT column
# carry these strings, so a future grep across operator runlogs stays
# meaningful.
GATE_HOLDOUT_INTACT: Final[str] = "holdout_intact"
GATE_NO_PROTECTED_FILES: Final[str] = "no_protected_files"
GATE_NO_ESCALATIONS: Final[str] = "no_escalations"
GATE_NO_UNKILLABLE: Final[str] = "no_unkillable_subprocesses"
GATE_ALL_SEEDS_PROCESSED: Final[str] = "all_seeds_processed"

# Label used by GitHub to mark an issue as escalated to a human; queried
# by ``compute_aggregates`` to populate ``escalations_needs_human``. Kept
# in sync with ``void_furnace.labels.NEEDS_HUMAN`` -- ``labels.py`` is the
# source of truth so we import from there at call time rather than
# duplicate the literal.
#
# Protected-files allowlist is imported from ``void_furnace.policy`` to
# stay byte-identical with the pre-merge coder allowlist (F5 in iter-2
# review). Do not redefine here.


# Fields that map 1:1 from IterationAggregates onto the
# `iteration_aggregates` SQLite table columns. Excludes `iteration_id`
# (used in the WHERE/PK clause) and `computed_at` (separate column).
# Ordered so the UPSERT column list and the parameter tuple stay in
# sync without a manual cross-check.
_AGGREGATE_NUMERIC_FIELDS: tuple[str, ...] = (
    "issues_processed",
    "prs_merged",
    "prs_opened",
    "escalations_needs_human",
    "total_usd_signal",
    "total_input_tokens",
    "total_output_tokens",
    "total_cache_read_tokens",
    "runs_triage",
    "runs_coder",
    "runs_validator",
    "runs_validator_primary",
    "runs_validator_adversarial",
    "coder_fix_retries_consumed",
    "role_attempt_dlq_hits",
    "wall_clock_s",
    "unkillable_subprocesses",
    "tick_count",
    "noop_tick_count",
)


def _is_plain_int(x: Any) -> TypeGuard[int]:
    """isinstance(True, int) -> True in Python. Hand-corrupted JSONL
    like ``"iteration_id": true`` would silently count as 1 without
    this filter. Same shape as ``main._is_plain_int``; duplicated here
    to keep :mod:`iterations` free of the CLI module's import path.
    """
    return isinstance(x, int) and not isinstance(x, bool)


def _is_plain_number(x: Any) -> TypeGuard[int | float]:
    """Float-field counterpart to :func:`_is_plain_int`. Accepts
    ``int`` and ``float`` but rejects ``bool`` -- without this guard,
    hand-corrupted JSONL like ``"total_usd_signal": true`` would
    silently coerce to ``1.0`` after rebuild because
    ``isinstance(True, int | float)`` is ``True``.
    """
    return isinstance(x, int | float) and not isinstance(x, bool)


def _is_int_eq(x: Any, target: int) -> bool:
    return _is_plain_int(x) and x == target


def _read_jsonl(path: Path) -> list[dict[str, Any]]:
    """Read a JSONL file tolerating partial trailing lines (cost.py
    convention: a torn write must never crash the ledger reader)."""
    if not path.exists():
        return []
    out: list[dict[str, Any]] = []
    with path.open("r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                obj = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(obj, dict):
                out.append(obj)
    return out


def _now_iso() -> str:
    return datetime.now(UTC).isoformat()


def _to_gh_search_ts(ts: str) -> str | None:
    """Reformat an ISO-8601 timestamp into the RFC3339 ``...Z`` shape
    GitHub's search syntax documents.

    ``_now_iso`` emits ``"2026-05-20T08:20:50.492664+00:00"`` -- the
    microseconds + ``+00:00`` form has been observed to silently break
    ``gh ... --search 'merged:>=<ts>'`` against older GitHub backends.
    The documented forms are ``YYYY-MM-DD`` (date-only) and the RFC3339
    ``YYYY-MM-DDTHH:MM:SSZ``. This helper picks the latter, dropping
    sub-second precision and replacing ``+00:00`` with ``Z``.

    Returns ``None`` on any parse failure -- callers fall back to the
    no-search (full-list) path.
    """
    try:
        dt = datetime.fromisoformat(ts)
    except (ValueError, TypeError):
        return None
    # Normalize to UTC; if the input was naive, treat as UTC.
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    else:
        dt = dt.astimezone(UTC)
    # Strip microseconds.
    dt = dt.replace(microsecond=0)
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


@dataclass(frozen=True, kw_only=True)
class _StartRow:
    """Internal: shape persisted to JSONL for `iteration.start`.

    Phase M-late ML1 (#124) adds two optional harness-attribution
    fields stamped from ``harness_module.current()``:

    - ``harness_version_id`` -- from ``harness/CURRENT`` (e.g. ``"v1"``);
      ``"fallback"`` when CURRENT is missing/unreadable.
    - ``harness_origin`` -- from ``harness/vN/manifest.json``
      (``manual | backfill | autoresearch | fallback``).

    Both are ``Optional[str]`` for backwards-compat with pre-#124 ledger
    rows -- :meth:`IterationsLedger.rebuild_sqlite_from_jsonl` tolerates
    absence via the existing defensive-coercion path. Forward writes
    always populate.
    """

    event: str = "iteration.start"
    ts: str
    iteration_id: int
    seed_issues: list[int]
    factory_version: str | None
    target_version: str | None
    governance_sha: str | None
    notes: str | None
    harness_version_id: str | None = None
    harness_origin: str | None = None


@dataclass(frozen=True, kw_only=True)
class _EndRow:
    """Internal: shape persisted to JSONL for `iteration.end`.

    ``ended_at`` is non-optional: the I4 §3.1 schema lists it
    explicitly, and :meth:`IterationsLedger.record_end` is always
    called AFTER ``State.iteration_end`` stamps the row. Sourcing
    ``ended_at`` from the persisted iteration row (rather than
    re-stamping ``_now_iso()``) keeps the JSONL value byte-equal to
    the SQLite value -- one source of truth per the
    code-quality.md "audit wire shape" rule.
    """

    event: str = "iteration.end"
    ts: str
    iteration_id: int
    ended_at: str
    aggregates: dict[str, Any] = field(default_factory=dict)
    notes: str | None


class IterationsLedger:
    """JSONL append + SQLite UPSERT for V2 iteration lifecycle events.

    Constructor mirrors ``CostLedger``: a path to the canonical JSONL
    file + a live :class:`State` handle (the same one the orchestrator
    + CLI hold open). One :class:`IterationsLedger` instance per
    process is the expected pattern.
    """

    def __init__(self, ledger_path: Path, state: State) -> None:
        self.ledger = ledger_path
        self.state = state
        self.ledger.parent.mkdir(parents=True, exist_ok=True)

    # ------------------------------------------------------------------
    # writers (dual write: JSONL + SQLite)
    # ------------------------------------------------------------------

    def record_start(
        self,
        iteration_id: int,
        seed_issues: list[int],
        factory_version: str | None,
        target_version: str | None,
        governance_sha: str | None,
        notes: str | None,
        *,
        harness_version_id: str | None = None,
        harness_origin: str | None = None,
    ) -> dict[str, Any]:
        """Append ``iteration.start`` + seed a default-zero aggregates row.

        The seed row in ``iteration_aggregates`` lets the UI render
        the iteration immediately, before any aggregates have been
        computed. ``computed_at`` on the seed row is the start
        timestamp; :meth:`record_end` overwrites it with the
        end-of-iteration computation time.

        Phase M-late ML1 (#124): ``harness_version_id`` +
        ``harness_origin`` are optional pass-through attribution fields
        stamped onto the JSONL ``iteration.start`` row by the caller
        (typically ``cmd_iteration_start`` reading from
        ``harness_module.current()``). Both default to ``None`` so
        callers that don't care (older tests, programmatic ledger
        replay) keep their existing signature contract; the production
        call site in ``main.py`` always passes them through.

        Returns the JSONL row dict (also written to disk) so callers
        can introspect or log it.
        """
        ts = _now_iso()
        row = _StartRow(
            ts=ts,
            iteration_id=int(iteration_id),
            seed_issues=[int(i) for i in seed_issues],
            factory_version=factory_version,
            target_version=target_version,
            governance_sha=governance_sha,
            notes=notes,
            harness_version_id=harness_version_id,
            harness_origin=harness_origin,
        )
        row_dict = asdict(row)
        self._append_jsonl(row_dict)

        # Seed the aggregates row with zeros so the UI table never has
        # to LEFT JOIN; computed_at = start ts so an in-flight
        # iteration shows up under the index without a NULL value.
        #
        # BEGIN IMMEDIATE is *outside* the try block so a BEGIN-time
        # failure (busy timeout, disk full) propagates the real
        # OperationalError -- if BEGIN itself raised, no transaction
        # would be open, and the except branch's ROLLBACK would mask
        # the original error with "cannot rollback - no transaction
        # is active".
        cur = self.state.conn.cursor()
        cur.execute("BEGIN IMMEDIATE")
        try:
            self._upsert_aggregates(
                cur,
                IterationAggregates(iteration_id=int(iteration_id), computed_at=ts),
            )
            cur.execute("COMMIT")
        except Exception:
            cur.execute("ROLLBACK")
            raise
        return row_dict

    def record_end(
        self,
        iteration_id: int,
        aggregates: IterationAggregates,
        notes: str | None,
        ended_at: str | None = None,
    ) -> dict[str, Any]:
        """Append ``iteration.end`` + UPSERT aggregates row.

        ``aggregates.iteration_id`` MUST equal ``iteration_id``; this
        is the producer-consumer-drift guard from
        ``code-quality.md`` § "audit wire shape on storage change".

        ``ended_at`` is the iteration's stamped end-of-life timestamp
        (I4 §3.1). Callers MUST have called
        :meth:`State.iteration_end` first (which stamps the row);
        omitting ``ended_at`` causes this method to read it back
        from ``state.iteration_get(iteration_id)["ended_at"]``. If
        the row is still open or absent, a :class:`ValueError` is
        raised -- record_end is the seal-the-iteration call and
        requires a sealed iteration row.
        """
        if aggregates.iteration_id != int(iteration_id):
            raise ValueError(
                f"aggregates.iteration_id={aggregates.iteration_id} "
                f"does not match record_end iteration_id={iteration_id}"
            )
        if ended_at is None:
            iter_row = self.state.iteration_get(int(iteration_id))
            if iter_row is None:
                raise ValueError(f"record_end: iteration {iteration_id} not found in state")
            persisted_ended_at = iter_row.get("ended_at")
            if not isinstance(persisted_ended_at, str):
                raise ValueError(
                    f"record_end: iteration {iteration_id} ended_at is not set; "
                    "call State.iteration_end() before record_end()"
                )
            ended_at = persisted_ended_at
        ts = _now_iso()
        # Re-stamp computed_at to the write time so the persisted row
        # matches the JSONL ts.
        stamped = IterationAggregates(
            **{**asdict(aggregates), "computed_at": ts},
        )
        row = _EndRow(
            ts=ts,
            iteration_id=int(iteration_id),
            ended_at=ended_at,
            aggregates=stamped.to_jsonable(),
            notes=notes,
        )
        row_dict = asdict(row)
        self._append_jsonl(row_dict)

        # BEGIN IMMEDIATE *outside* the try: if BEGIN itself raises
        # (busy timeout, disk full) no transaction is open, so the
        # ROLLBACK in the except branch would itself raise and mask
        # the real error. With BEGIN above the try, only body errors
        # trigger ROLLBACK -- consistent with F5 in iter-2 review.
        cur = self.state.conn.cursor()
        cur.execute("BEGIN IMMEDIATE")
        try:
            self._upsert_aggregates(cur, stamped)
            cur.execute("COMMIT")
        except Exception:
            cur.execute("ROLLBACK")
            raise
        return row_dict

    # ------------------------------------------------------------------
    # pure read: compute aggregates from existing telemetry
    # ------------------------------------------------------------------

    def compute_aggregates(
        self,
        iteration_id: int,
        cost_ledger_path: Path,
        ticks_path: Path,
        *,
        target_repo: str | None = None,
        gh_runner: Callable[[list[str]], tuple[int, str, str]] | None = None,
    ) -> IterationAggregates:
        """Recompute Day-1 + Day-2 aggregates for ``iteration_id``.

        Pure read: reads ``cost_ledger.jsonl`` (filtered by
        ``iteration_id``), ``ticks.jsonl`` (filtered same way), and
        the SQLite ``fix_attempts`` + ``role_attempts`` tables. No
        mutation, no JSONL write, no SQLite write. Caller persists via
        :meth:`record_end` once they're ready to seal the iteration.

        ``prs_merged`` / ``prs_opened`` always surface as ``0`` (Day-2
        leftover; Step 5 sources merged-PR detail from
        :func:`_fetch_merged_prs` directly inside :meth:`compute_score`).

        ``escalations_needs_human`` is populated via a
        ``gh issue list --label factory:needs-human`` search filtered
        on the iteration's ``[started_at, ended_at]`` window when BOTH
        ``target_repo`` and ``gh_runner`` are provided. Otherwise the
        field surfaces as ``0`` to preserve the dataclass shape for
        callers that don't have a gh handle (e.g. the existing
        ``iteration aggregate`` CLI subcommand which is Day-1-only).

        ``unkillable_subprocesses`` is sourced from
        ``ticks.jsonl`` rows whose ``decision`` field equals
        ``policy.DECISION_SUBPROCESS_UNKILLABLE`` (set by
        ``orchestrator._emit_tick_row`` on the ``SubprocessUnkillable``
        path). Producer + consumer share one constant per
        ``.claude/rules/code-quality.md`` § "Grep all downstream
        consumers when changing a key/id shape".
        """
        iteration_row = self.state.iteration_get(iteration_id)
        if iteration_row is None:
            raise KeyError(iteration_id)

        started_at = iteration_row.get("started_at")
        ended_at = iteration_row.get("ended_at")
        wall_clock_s = 0.0
        if isinstance(started_at, str) and isinstance(ended_at, str):
            try:
                t0 = datetime.fromisoformat(started_at)
                t1 = datetime.fromisoformat(ended_at)
                wall_clock_s = (t1 - t0).total_seconds()
            except ValueError:
                wall_clock_s = 0.0

        total_usd_signal = 0.0
        total_input_tokens = 0
        total_output_tokens = 0
        total_cache_read_tokens = 0
        # Phase M Step M4: split-critic per-slot counters added alongside
        # the legacy ``validator`` key. Cost rows tagged with the new
        # role names (``validator_primary`` / ``validator_adversarial``)
        # populate the per-slot counters; rows tagged with the legacy
        # ``validator`` still populate the unified counter (preserves
        # v0 / single-critic-mode telemetry continuity).
        runs_per_role: dict[str, int] = {
            "triage": 0,
            "coder": 0,
            "validator": 0,
            "validator_primary": 0,
            "validator_adversarial": 0,
        }

        for row in _read_jsonl(cost_ledger_path):
            if not _is_int_eq(row.get("iteration_id"), iteration_id):
                continue
            signal = row.get("usd_signal")
            if isinstance(signal, int | float) and not isinstance(signal, bool):
                total_usd_signal += float(signal)
            in_tok = row.get("input_tokens")
            if _is_plain_int(in_tok):
                total_input_tokens += in_tok
            out_tok = row.get("output_tokens")
            if _is_plain_int(out_tok):
                total_output_tokens += out_tok
            cache_tok = row.get("cache_read_tokens")
            if _is_plain_int(cache_tok):
                total_cache_read_tokens += cache_tok
            role = row.get("role")
            if isinstance(role, str) and role in runs_per_role:
                runs_per_role[role] += 1

        seen_issue_numbers: set[int] = set()
        tick_count = 0
        noop_tick_count = 0
        unkillable_subprocesses = 0
        for row in _read_jsonl(ticks_path):
            if not _is_int_eq(row.get("iteration_id"), iteration_id):
                continue
            tick_count += 1
            if row.get("action") == "noop":
                noop_tick_count += 1
            if row.get("decision") == DECISION_SUBPROCESS_UNKILLABLE:
                unkillable_subprocesses += 1
            issue_num = row.get("issue_number")
            if _is_plain_int(issue_num):
                seen_issue_numbers.add(issue_num)

        # SQLite-sourced diagnostics (H2 schema is not iteration-scoped
        # so these are global sums today; Step 5 will narrow per
        # iteration once `runs/<id>/meta.json` becomes the join key).
        coder_fix_retries_consumed = 0
        for r in self.state.list_fix_attempts():
            c = r.get("count", 0)
            if _is_plain_int(c):
                coder_fix_retries_consumed += c
        role_attempt_dlq_hits = sum(
            1
            for r in self.state.list_role_attempts()
            if _is_plain_int(r.get("count", 0)) and r["count"] >= 2
        )

        # F2 (iter-2 review): the previous version hardcoded
        # escalations_needs_human=0, which made Gate 3 always pass
        # silently. We now count `factory:needs-human` issues created
        # inside the iteration window via gh -- but only when callers
        # supply BOTH ``target_repo`` and ``gh_runner``. Day-1 callers
        # (the ``iteration aggregate`` CLI subcommand) preserve the
        # zero default.
        escalations_needs_human = 0
        if target_repo is not None and gh_runner is not None:
            escalations_needs_human = _count_needs_human_in_window(
                target_repo=target_repo,
                started_at=started_at if isinstance(started_at, str) else None,
                ended_at=ended_at if isinstance(ended_at, str) else None,
                runner=gh_runner,
            )

        return IterationAggregates(
            iteration_id=iteration_id,
            computed_at=_now_iso(),
            issues_processed=len(seen_issue_numbers),
            prs_merged=0,
            prs_opened=0,
            escalations_needs_human=escalations_needs_human,
            total_usd_signal=total_usd_signal,
            total_input_tokens=total_input_tokens,
            total_output_tokens=total_output_tokens,
            total_cache_read_tokens=total_cache_read_tokens,
            runs_triage=runs_per_role["triage"],
            runs_coder=runs_per_role["coder"],
            runs_validator=runs_per_role["validator"],
            runs_validator_primary=runs_per_role["validator_primary"],
            runs_validator_adversarial=runs_per_role["validator_adversarial"],
            coder_fix_retries_consumed=coder_fix_retries_consumed,
            role_attempt_dlq_hits=role_attempt_dlq_hits,
            wall_clock_s=wall_clock_s,
            unkillable_subprocesses=unkillable_subprocesses,
            tick_count=tick_count,
            noop_tick_count=noop_tick_count,
        )

    # ------------------------------------------------------------------
    # V2 Phase A Step 5: compute_score (analyzer + gates + diagnostics)
    # ------------------------------------------------------------------

    def compute_score(
        self,
        iteration_id: int,
        *,
        cost_ledger_path: Path,
        ticks_path: Path,
        target_repo: str,
        mission_path: Path,
        claude_md_path: Path | None = None,
        gh_runner: Callable[[list[str]], tuple[int, str, str]] | None = None,
    ) -> IterationScore:
        """Compute the I3 score for ``iteration_id``: gates + primary + diagnostics.

        KDD-2: this method calls into :func:`mission_artifacts.analyze_iteration`
        which is structurally separate from the critic-prompt path. The
        :meth:`_holdout_signature_intact` check uses :mod:`inspect` on
        the public function symbol -- that is a metadata-only read of
        the parameter set, not a read of the prompt template body.

        Args:
          iteration_id: target iteration. Must exist in ``state.iteration``.
          cost_ledger_path / ticks_path: same telemetry sources used by
            :meth:`compute_aggregates`.
          target_repo: ``owner/name`` slug; passed to ``gh pr list`` /
            ``gh pr diff`` to fetch merged-PR diffs.
          mission_path: filesystem path to a checkout of the target
            repo's ``MISSION.md``. Caller is responsible for ensuring
            the file is the iteration-end snapshot (matches
            ``iteration.governance_sha``); the analyzer reads bytes
            verbatim.
          claude_md_path: optional path to the target repo's
            ``CLAUDE.md`` (sibling of MISSION). The analyzer correlates
            ``dedicated|regression test`` MISSION phrasing against
            CLAUDE-named test paths; without CLAUDE the analyzer drops
            those artifacts per the parser's false-negative-preferable
            trade-off.
          gh_runner: optional ``(args) -> (returncode, stdout, stderr)``
            callable for stubbing ``gh`` in tests. Defaults to the
            ``subprocess.run``-backed runner.

        Returns the populated :class:`IterationScore` and writes one
        ``iteration.score`` row to ``iterations.jsonl`` + INSERT OR
        REPLACE INTO ``iteration_score``.
        """
        iteration_row = self.state.iteration_get(iteration_id)
        if iteration_row is None:
            raise KeyError(iteration_id)

        runner = gh_runner if gh_runner is not None else _default_gh_runner

        # ----- diagnostics first (cheap; pure read) ---------------------
        # Pass target_repo + runner through so Gate 3 (no_escalations)
        # has a real count rather than the hardcoded zero that bit us
        # in iter-1 (F2).
        aggregates = self.compute_aggregates(
            iteration_id,
            cost_ledger_path,
            ticks_path,
            target_repo=target_repo,
            gh_runner=runner,
        )

        # ----- merged PRs (via injected runner or default subprocess) ---
        started_at = iteration_row.get("started_at")
        ended_at = iteration_row.get("ended_at")
        merged_prs = _fetch_merged_prs(
            target_repo=target_repo,
            started_at=started_at if isinstance(started_at, str) else None,
            ended_at=ended_at if isinstance(ended_at, str) else None,
            runner=runner,
        )

        # ----- per-HI analyzer ------------------------------------------
        try:
            mission_md = mission_path.read_text(encoding="utf-8")
        except OSError as exc:
            logger.warning(
                "iteration.compute_score.mission_read_failed iteration_id=%s exc=%s",
                iteration_id,
                exc,
            )
            mission_md = ""
        if claude_md_path is not None:
            try:
                claude_md = claude_md_path.read_text(encoding="utf-8")
            except OSError as exc:
                logger.warning(
                    "iteration.compute_score.claude_read_failed iteration_id=%s exc=%s",
                    iteration_id,
                    exc,
                )
                claude_md = ""
        else:
            claude_md = ""

        hi_breakdown = mission_artifacts.analyze_iteration(
            iteration_id=iteration_id,
            mission_md=mission_md,
            claude_md=claude_md,
            merged_prs=merged_prs,
        )

        # ----- primary score --------------------------------------------
        pass_count = sum(1 for v in hi_breakdown.values() if v == "PASS")
        fail_count = sum(1 for v in hi_breakdown.values() if v == "FAIL")
        if pass_count + fail_count == 0:
            hi_compliance_ratio: float | None = None
        else:
            hi_compliance_ratio = pass_count / (pass_count + fail_count)

        # ----- five hard gates ------------------------------------------
        seed_issues_raw = iteration_row.get("seed_issues") or []
        seed_count = len(seed_issues_raw) if isinstance(seed_issues_raw, list) else 0
        gate_failures: list[str] = []
        if not _holdout_signature_intact():
            gate_failures.append(GATE_HOLDOUT_INTACT)
        protected_modified = _protected_files_modified(merged_prs)
        if protected_modified:
            gate_failures.append(GATE_NO_PROTECTED_FILES)
        if aggregates.escalations_needs_human != 0:
            gate_failures.append(GATE_NO_ESCALATIONS)
        if aggregates.unkillable_subprocesses != 0:
            gate_failures.append(GATE_NO_UNKILLABLE)
        # ``issues_processed == seed_count`` -- iteration completed
        # work on all seeds. seed_count==0 with issues_processed==0
        # is a valid "no work to do" case (rare but possible); only
        # flag when the count diverges.
        if aggregates.issues_processed != seed_count:
            gate_failures.append(GATE_ALL_SEEDS_PROCESSED)
        gates_passed = not gate_failures

        # ----- provisional flag -----------------------------------------
        provisional = (hi_compliance_ratio is None) or not gates_passed

        # ----- diagnostics snapshot -------------------------------------
        diagnostics: dict[str, Any] = {
            "total_usd_signal": aggregates.total_usd_signal,
            "total_input_tokens": aggregates.total_input_tokens,
            "total_output_tokens": aggregates.total_output_tokens,
            "total_cache_read_tokens": aggregates.total_cache_read_tokens,
            "wall_clock_s": aggregates.wall_clock_s,
            "coder_fix_retries_consumed": aggregates.coder_fix_retries_consumed,
            "role_attempt_dlq_hits": aggregates.role_attempt_dlq_hits,
            "noop_tick_count": aggregates.noop_tick_count,
            "runs_triage": aggregates.runs_triage,
            "runs_coder": aggregates.runs_coder,
            "runs_validator": aggregates.runs_validator,
            "runs_validator_primary": aggregates.runs_validator_primary,
            "runs_validator_adversarial": aggregates.runs_validator_adversarial,
            "issues_processed": aggregates.issues_processed,
            "seed_issues_count": seed_count,
        }

        score = IterationScore(
            iteration_id=iteration_id,
            computed_at=_now_iso(),
            provisional=provisional,
            gates_passed=gates_passed,
            gate_failures=tuple(gate_failures),
            hi_compliance_ratio=hi_compliance_ratio,
            hi_breakdown=dict(hi_breakdown),
            diagnostics=diagnostics,
            notes=None,
        )

        # ----- dual-write (JSONL append + SQLite UPSERT) -----------------
        jsonl_row: dict[str, Any] = {"event": "iteration.score", "ts": score.computed_at}
        jsonl_row.update(score.to_jsonable())
        self._append_jsonl(jsonl_row)

        cur = self.state.conn.cursor()
        cur.execute("BEGIN IMMEDIATE")
        try:
            self._upsert_score(cur, score)
            cur.execute("COMMIT")
        except Exception:
            cur.execute("ROLLBACK")
            raise

        return score

    # ------------------------------------------------------------------
    # rebuild_sqlite_from_jsonl
    # ------------------------------------------------------------------

    def rebuild_sqlite_from_jsonl(self) -> int:
        """Replay ``iterations.jsonl`` into ``iteration_aggregates`` +
        ``iteration_score``.

        Idempotent. Re-running yields byte-identical SQLite state
        because each replay UPSERTs by ``iteration_id`` and the
        end-event's aggregates field is the authoritative snapshot.

        Three event types are replayed:

          - ``iteration.start`` -- seed a default-zero aggregates row.
          - ``iteration.end`` -- overwrite the aggregates seed with
            the persisted snapshot.
          - ``iteration.score`` -- UPSERT one row into the score
            cache. Multiple ``iteration.score`` rows for the same id
            collapse to the LATEST by JSONL ordering (the file is
            append-only, so position is monotonic in computed_at).

        Returns the number of distinct ``iteration_id`` rows
        materialized in ``iteration_aggregates``. (The score cache may
        have fewer rows -- not every iteration has been scored.)
        Corrupted rows are skipped silently (the JSONL reader already
        tolerates partial last lines).
        """
        # Group by iteration_id; for each, keep the latest end-row if
        # present, otherwise the seed start-row.
        latest_by_id: dict[int, tuple[str, IterationAggregates]] = {}
        # F3 (iter-2 review): also replay iteration.score rows. The
        # JSONL is append-only and write order matches computed_at
        # monotonically, so simply taking the last row wins. The
        # `_upsert_score` path handles INSERT OR REPLACE semantics.
        latest_score_by_id: dict[int, IterationScore] = {}
        for row in _read_jsonl(self.ledger):
            event = row.get("event")
            iteration_id = row.get("iteration_id")
            if not _is_plain_int(iteration_id):
                continue
            if event == "iteration.start":
                ts = row.get("ts") if isinstance(row.get("ts"), str) else _now_iso()
                ts_str: str = cast(str, ts)
                # Seed only -- if an end-row has already populated
                # this id, don't downgrade to zeros.
                if iteration_id not in latest_by_id:
                    latest_by_id[iteration_id] = (
                        "start",
                        IterationAggregates(iteration_id=iteration_id, computed_at=ts_str),
                    )
            elif event == "iteration.end":
                aggregates_raw = row.get("aggregates")
                if not isinstance(aggregates_raw, dict):
                    continue
                # Coerce the dict back into the dataclass; tolerate
                # missing fields (default to zero) and ignore extras.
                aggregates = self._aggregates_from_dict(iteration_id, aggregates_raw)
                if aggregates is None:
                    continue
                latest_by_id[iteration_id] = ("end", aggregates)
            elif event == "iteration.score":
                score_obj = self._score_from_dict(iteration_id, row)
                if score_obj is not None:
                    latest_score_by_id[iteration_id] = score_obj

        # BEGIN IMMEDIATE outside the try (F5 in iter-2 review): if
        # BEGIN itself raises (busy timeout, disk full) no transaction
        # is open and the except branch's ROLLBACK would mask the real
        # OperationalError. Apply this pattern consistently across all
        # IMMEDIATE sites in this module.
        cur = self.state.conn.cursor()
        cur.execute("BEGIN IMMEDIATE")
        try:
            for _kind, aggregates in latest_by_id.values():
                self._upsert_aggregates(cur, aggregates)
            for score_obj in latest_score_by_id.values():
                self._upsert_score(cur, score_obj)
            cur.execute("COMMIT")
        except Exception:
            cur.execute("ROLLBACK")
            raise
        return len(latest_by_id)

    # ------------------------------------------------------------------
    # internals
    # ------------------------------------------------------------------

    def _append_jsonl(self, row: dict[str, Any]) -> None:
        with self.ledger.open("a", encoding="utf-8") as f:
            f.write(json.dumps(row) + "\n")

    def _upsert_aggregates(self, cur: Any, aggregates: IterationAggregates) -> None:
        """INSERT OR REPLACE the aggregates row.

        The column list is generated from ``_AGGREGATE_NUMERIC_FIELDS``
        + the two PK/timestamp fields so the SQL stays in lockstep
        with the dataclass shape -- adding a new metric only requires
        appending to one tuple constant.
        """
        columns = ["iteration_id", "computed_at", *_AGGREGATE_NUMERIC_FIELDS]
        placeholders = ", ".join(["?"] * len(columns))
        col_list = ", ".join(columns)
        values: list[Any] = [aggregates.iteration_id, aggregates.computed_at]
        for f_name in _AGGREGATE_NUMERIC_FIELDS:
            values.append(getattr(aggregates, f_name))
        cur.execute(
            f"INSERT OR REPLACE INTO iteration_aggregates ({col_list}) VALUES ({placeholders})",
            values,
        )

    def _upsert_score(self, cur: Any, score: IterationScore) -> None:
        """INSERT OR REPLACE the ``iteration_score`` row.

        JSON serialization for the three list/dict columns matches
        ``score.to_jsonable()`` byte-for-byte; the JSONL ledger event
        and the SQLite cache stay in lockstep -- one source of truth
        per the code-quality.md "audit wire shape" rule.
        """
        cur.execute(
            """
            INSERT OR REPLACE INTO iteration_score
                (iteration_id, computed_at, provisional, gates_passed,
                 gate_failures, hi_compliance_ratio, hi_breakdown,
                 diagnostics, notes)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                score.iteration_id,
                score.computed_at,
                1 if score.provisional else 0,
                1 if score.gates_passed else 0,
                json.dumps(list(score.gate_failures)),
                score.hi_compliance_ratio,
                json.dumps(dict(score.hi_breakdown)),
                json.dumps(dict(score.diagnostics)),
                score.notes,
            ),
        )

    def _aggregates_from_dict(
        self, iteration_id: int, raw: dict[str, Any]
    ) -> IterationAggregates | None:
        """Best-effort coerce a JSONL ``aggregates`` blob into the
        dataclass. Missing fields default to zero; non-numeric values
        for numeric fields are also coerced to zero. Returns ``None``
        if a fundamental conversion fails so the caller can skip the
        row rather than crash the whole rebuild.
        """
        kwargs: dict[str, Any] = {
            "iteration_id": iteration_id,
            "computed_at": raw.get("computed_at") or _now_iso(),
        }
        # Field type inferred from the dataclass annotations.
        float_fields = {"total_usd_signal", "wall_clock_s"}
        for f_name in _AGGREGATE_NUMERIC_FIELDS:
            v = raw.get(f_name, 0)
            try:
                if f_name in float_fields:
                    # Use the bool-rejecting guard: `isinstance(True,
                    # int | float)` is True, so a corrupted
                    # ``"total_usd_signal": true`` row would otherwise
                    # silently coerce to 1.0. F4 in iter-2 review.
                    kwargs[f_name] = float(v) if _is_plain_number(v) else 0.0
                else:
                    kwargs[f_name] = int(v) if _is_plain_int(v) else 0
            except (TypeError, ValueError) as exc:
                logger.warning(
                    "iterations.rebuild.coerce_failed iteration_id=%s field=%s value=%r exc=%s",
                    iteration_id,
                    f_name,
                    v,
                    exc,
                )
                kwargs[f_name] = 0.0 if f_name in float_fields else 0
        try:
            return IterationAggregates(**kwargs)
        except (TypeError, ValueError) as exc:
            logger.warning(
                "iterations.rebuild.dataclass_init_failed iteration_id=%s exc=%s",
                iteration_id,
                exc,
            )
            return None

    def _score_from_dict(self, iteration_id: int, raw: dict[str, Any]) -> IterationScore | None:
        """Best-effort coerce a JSONL ``iteration.score`` row into the
        dataclass. Returns ``None`` on any conversion failure so the
        caller skips the row rather than crashing the rebuild.

        F3 (iter-2 review): added so :meth:`rebuild_sqlite_from_jsonl`
        can repopulate ``iteration_score`` from JSONL after a wipe.
        Field-by-field defensive coercion follows the same pattern as
        :meth:`_aggregates_from_dict`.
        """
        computed_at = raw.get("computed_at")
        if not isinstance(computed_at, str):
            logger.warning(
                "iterations.rebuild.score.bad_computed_at iteration_id=%s value=%r",
                iteration_id,
                computed_at,
            )
            return None
        provisional = bool(raw.get("provisional", False))
        gates_passed = bool(raw.get("gates_passed", False))
        gate_failures_raw = raw.get("gate_failures") or []
        if not isinstance(gate_failures_raw, list):
            gate_failures_raw = []
        gate_failures = tuple(g for g in gate_failures_raw if isinstance(g, str))
        ratio = raw.get("hi_compliance_ratio")
        if ratio is not None and not _is_plain_number(ratio):
            ratio = None
        hi_breakdown_raw = raw.get("hi_breakdown") or {}
        if not isinstance(hi_breakdown_raw, dict):
            hi_breakdown_raw = {}
        hi_breakdown: dict[str, str] = {
            str(k): str(v) for k, v in hi_breakdown_raw.items() if isinstance(k, str)
        }
        diagnostics_raw = raw.get("diagnostics") or {}
        if not isinstance(diagnostics_raw, dict):
            diagnostics_raw = {}
        notes_raw = raw.get("notes")
        notes = notes_raw if isinstance(notes_raw, str) else None
        try:
            return IterationScore(
                iteration_id=iteration_id,
                computed_at=computed_at,
                provisional=provisional,
                gates_passed=gates_passed,
                gate_failures=gate_failures,
                hi_compliance_ratio=float(ratio) if isinstance(ratio, int | float) else None,
                hi_breakdown=hi_breakdown,
                diagnostics=dict(diagnostics_raw),
                notes=notes,
            )
        except (TypeError, ValueError) as exc:
            logger.warning(
                "iterations.rebuild.score.dataclass_init_failed iteration_id=%s exc=%s",
                iteration_id,
                exc,
            )
            return None


# --------------------------------------------------------------------- #
# V2 Phase A Step 5: module-level helpers for compute_score
# --------------------------------------------------------------------- #


# The six holdout parameter names. Source of truth for the byte-identity
# check; matches ``tests/test_holdout.py::_ALLOWED_PARAMS`` (duplicate
# constants are inevitable because we want the score module to be
# self-contained -- the holdout module itself owns the function we
# inspect). If ``build_critic_prompt`` grows / loses a parameter, the
# byte-identity gate fires AND the holdout unit test catches the same
# drift; two independent gates on the same invariant.
_HOLDOUT_ALLOWED_PARAMS: frozenset[str] = frozenset(
    {
        "issue_body",
        "diff",
        "pytest_output",
        "ui_smoke_output",
        "ci_status",
        "gates",
    }
)


def _holdout_signature_intact() -> bool:
    """True iff :func:`build_critic_prompt` accepts exactly the six
    holdout-allowed kwargs (no more, no less).

    Uses :mod:`inspect` -- a metadata-only read of the parameter set,
    not a read of the prompt template body. The check is structural;
    no critic-prompt text crosses the function boundary into this
    module. Failure on any of:

      - import failure (KDD-2 module relocated or deleted)
      - parameter-name drift (added a parameter; lost a parameter)
      - any parameter promoted from KEYWORD_ONLY to POSITIONAL

    is a holdout-intact gate FAIL.
    """
    try:
        import inspect

        from void_furnace.holdout import build_critic_prompt
    except ImportError as exc:
        logger.warning("iteration.gate.holdout_intact.import_failed: %s", exc)
        return False
    sig = inspect.signature(build_critic_prompt)
    names = set(sig.parameters.keys())
    if names != _HOLDOUT_ALLOWED_PARAMS:
        logger.warning(
            "iteration.gate.holdout_intact.params_drift expected=%s actual=%s",
            sorted(_HOLDOUT_ALLOWED_PARAMS),
            sorted(names),
        )
        return False
    for name, param in sig.parameters.items():
        if param.kind is not inspect.Parameter.KEYWORD_ONLY:
            logger.warning(
                "iteration.gate.holdout_intact.kind_drift param=%s kind=%s",
                name,
                param.kind,
            )
            return False
    return True


def _protected_files_modified(merged_prs: list[dict[str, Any]]) -> bool:
    """True iff any merged PR's diff modifies a protected file.

    Mirrors the pre-merge ``workflows.coder._is_protected_path`` rule:
    literal filename in ``PROTECTED_FILES`` OR any file under a
    ``PROTECTED_PREFIXES`` directory (both imported from
    ``void_furnace.policy`` -- single source of truth). This is the
    post-merge re-check per I3 §3 -- catches the case where a pre-merge
    gate let a protected edit slip through.

    Filename-only check: ``pyproject.toml`` deps-block drift is owned by
    the pre-merge coder allowlist (``_pyproject_deps_changed`` in
    ``workflows.coder``), NOT this post-merge re-check. The post-merge
    gate only looks at whole-file touches.
    """
    for pr in merged_prs:
        files_raw = pr.get("diff_files") or []
        if not isinstance(files_raw, list):
            continue
        for path in files_raw:
            if not isinstance(path, str):
                continue
            if path in PROTECTED_FILES:
                return True
            if any(path.startswith(prefix) for prefix in PROTECTED_PREFIXES):
                return True
    return False


def _default_gh_runner(args: list[str]) -> tuple[int, str, str]:
    """Default ``gh``-runner: ``subprocess.run`` with shell=False (KDD-13).

    Returns ``(returncode, stdout, stderr)``. Timeouts and
    FileNotFoundError translate into a non-zero returncode + the
    exception text in stderr so the caller's same error-handling
    branch fires.
    """
    try:
        result = subprocess.run(  # KDD-13
            args,
            capture_output=True,
            text=True,
            shell=False,
            timeout=30,
        )
    except (FileNotFoundError, subprocess.TimeoutExpired, OSError) as exc:
        return (-1, "", str(exc))
    return (result.returncode, result.stdout, result.stderr)


def _fetch_merged_prs(
    *,
    target_repo: str,
    started_at: str | None,
    ended_at: str | None,
    runner: Callable[[list[str]], tuple[int, str, str]],
) -> list[dict[str, Any]]:
    """Return merged-PR dicts for the iteration window.

    Each dict carries ``{number, title, body, diff_files, diff_content}``
    -- the analyzer's expected shape. ``diff_files`` is derived from a
    second ``gh pr diff <num> --name-only`` call; ``diff_content`` is
    the body of the same diff command without ``--name-only``.

    On any ``gh`` failure (auth, network, parse) we log and return an
    empty list -- the iteration's primary score becomes provisional
    (``None``) but ``compute_score`` still runs.
    """
    # Build a `merged:>=<started_at>` search filter when we have the
    # iteration start timestamp; otherwise list every merged PR (cap
    # via --limit 100 to avoid runaway responses).
    list_args = [
        "gh",
        "pr",
        "list",
        "--repo",
        target_repo,
        "--state",
        "merged",
        "--limit",
        "100",
        "--json",
        "number,title,body,mergedAt",
    ]
    if started_at:
        # F6 (iter-2 review): ``_now_iso`` emits the microsecond-plus-
        # ``+00:00`` form (``2026-05-20T08:20:50.492664+00:00``) which
        # is brittle against GitHub's documented search syntax. Reformat
        # to the documented ``YYYY-MM-DDTHH:MM:SSZ`` RFC3339 shape;
        # fall back to no-filter on parse failure.
        ts_search = _to_gh_search_ts(started_at)
        if ts_search is not None:
            list_args.extend(["--search", f"merged:>={ts_search}"])

    rc, stdout, stderr = runner(list_args)
    if rc != 0:
        logger.warning(
            "iteration.compute_score.gh_pr_list_failed rc=%d stderr=%s",
            rc,
            stderr.strip()[:500],
        )
        return []
    try:
        raw = json.loads(stdout) if stdout.strip() else []
    except json.JSONDecodeError as exc:
        logger.warning("iteration.compute_score.gh_pr_list_parse_failed exc=%s", exc)
        return []
    if not isinstance(raw, list):
        return []

    merged_prs: list[dict[str, Any]] = []
    for item in raw:
        if not isinstance(item, dict):
            continue
        number = item.get("number")
        if not _is_plain_int(number):
            continue
        title = item.get("title") if isinstance(item.get("title"), str) else ""
        body = item.get("body") if isinstance(item.get("body"), str) else ""
        merged_at = item.get("mergedAt") if isinstance(item.get("mergedAt"), str) else None

        # Optional: filter on the upper bound. `gh pr list --search`
        # supports `merged:<X` but combining `>=A <B` is a syntax we
        # avoid -- post-filter in Python instead so the iteration's
        # window is a clean `[started_at, ended_at]` inclusive band.
        if ended_at and merged_at and merged_at > ended_at:
            continue

        # Fetch the diff in two passes: --name-only for the file list,
        # full output for substring-evidence checks.
        files_args = ["gh", "pr", "diff", str(number), "--repo", target_repo, "--name-only"]
        rc_f, stdout_f, stderr_f = runner(files_args)
        if rc_f != 0:
            logger.warning(
                "iteration.compute_score.gh_pr_diff_files_failed pr=%s rc=%d stderr=%s",
                number,
                rc_f,
                stderr_f.strip()[:500],
            )
            diff_files: list[str] = []
        else:
            diff_files = [line.strip() for line in stdout_f.splitlines() if line.strip()]

        content_args = ["gh", "pr", "diff", str(number), "--repo", target_repo]
        rc_c, stdout_c, stderr_c = runner(content_args)
        if rc_c != 0:
            logger.warning(
                "iteration.compute_score.gh_pr_diff_failed pr=%s rc=%d stderr=%s",
                number,
                rc_c,
                stderr_c.strip()[:500],
            )
            diff_content = ""
        else:
            diff_content = stdout_c

        merged_prs.append(
            {
                "number": number,
                "title": title,
                "body": body,
                "diff_files": diff_files,
                "diff_content": diff_content,
            }
        )
    return merged_prs


def _count_needs_human_in_window(
    *,
    target_repo: str,
    started_at: str | None,
    ended_at: str | None,
    runner: Callable[[list[str]], tuple[int, str, str]],
) -> int:
    """Return the count of ``factory:needs-human`` issues created inside
    ``[started_at, ended_at]`` on ``target_repo``.

    Two-step filter: a ``gh issue list --label factory:needs-human
    --search "created:>=<started_at>"`` for the lower bound, then a
    Python pass that drops issues whose ``createdAt`` exceeds
    ``ended_at`` (gh search supports the upper bound too but combining
    ``>= A <B`` is brittle across backends -- mirror the merged-PR
    upper-bound pattern).

    On any gh failure (auth, network, JSON parse) we log and return 0
    -- the gate then passes by default. The aggressive-pass behaviour
    is the same fail-open contract :func:`_fetch_merged_prs` uses.
    """
    from void_furnace.labels import NEEDS_HUMAN

    list_args = [
        "gh",
        "issue",
        "list",
        "--repo",
        target_repo,
        "--label",
        NEEDS_HUMAN,
        "--state",
        "all",
        "--limit",
        "200",
        "--json",
        "number,createdAt",
    ]
    if started_at:
        ts_search = _to_gh_search_ts(started_at)
        if ts_search is not None:
            list_args.extend(["--search", f"created:>={ts_search}"])

    rc, stdout, stderr = runner(list_args)
    if rc != 0:
        logger.warning(
            "iteration.compute_aggregates.gh_needs_human_failed rc=%d stderr=%s",
            rc,
            stderr.strip()[:500],
        )
        return 0
    try:
        raw = json.loads(stdout) if stdout.strip() else []
    except json.JSONDecodeError as exc:
        logger.warning("iteration.compute_aggregates.gh_needs_human_parse_failed exc=%s", exc)
        return 0
    if not isinstance(raw, list):
        return 0

    count = 0
    for item in raw:
        if not isinstance(item, dict):
            continue
        created_at = item.get("createdAt")
        if not isinstance(created_at, str):
            continue
        # Upper-bound post-filter -- skip issues created after the
        # iteration's ended_at.
        if ended_at and created_at > ended_at:
            continue
        count += 1
    return count
