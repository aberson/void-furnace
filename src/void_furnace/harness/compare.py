"""Operator A/B harness comparison (Phase M Step M10).

Compares two harness versions head-to-head on the same set of seed
issues against a DEDICATED test target repo. For each seed: temporarily
checkout vA, run one tick on the seed, capture outcome (PR merged?
cost? duration? optional judge scores); checkout vB, run one tick,
capture; restore the operator's original ``harness/CURRENT`` pointer in
a ``try/finally`` so a mid-loop failure never strands the substrate on
``vB``.

Safety: the comparison MUTATES factory state (ticks open PRs, advance
labels, write cost ledger rows). It MUST run against a separate test
target -- a dedicated ``aberson/void_furnace_calc_test`` repo, NOT
production ``aberson/void_furnace_calc``. The safety gate refuses to
run when ``--target-repo`` is missing OR matches
:data:`void_furnace.config.PRODUCTION_TARGET_REPO`.

Output: ``report.md`` + ``scores.jsonl`` under
``harness/_tmp/compare-<timestamp>/`` mirroring the M7 benchmark CLI's
shape. JSONL has one ``{"kind": "header", ...}`` line followed by one
``{"kind": "row", ...}`` per (seed, version) pair so Phase N consumers
can stream the file line-by-line.

Dependency-injection seams (mirroring M7):
  - ``tick_runner(version, seed, target_repo) -> CompareOutcome`` --
    invoked once per (seed, version) pair. Production default wires
    through :func:`void_furnace.orchestrator.tick`; tests pass a stub
    that returns a synthetic outcome without touching the substrate.
  - ``judge_client_factory`` -- when ``--benchmark`` is set, the outcome
    text from each tick is scored via :mod:`void_furnace.benchmark.judge`.
  - ``now`` -- timestamp source, defaults to UTC ISO8601.
"""

from __future__ import annotations

import argparse
import json
import logging
import re
import sys
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Final

from void_furnace.benchmark.judge import JudgeScores
from void_furnace.benchmark.judge import score as judge_score
from void_furnace.config import PRODUCTION_TARGET_REPO
from void_furnace.harness import loader
from void_furnace.models.protocol import ModelClient

logger = logging.getLogger(__name__)

# Default rubric applied to the captured tick outcome text when the
# operator passes ``--benchmark`` without a custom rubric path. The CLI
# does not currently expose a rubric override -- M11's UAT exercises
# the default-rubric path. Phase N can extend.
_DEFAULT_JUDGE_RUBRIC: Final[str] = (
    "Score 0-10 on whether the factory tick produced a useful, "
    "merge-quality result for the seed issue. Higher = closer to "
    "shippable; lower = noisy / wrong direction / no progress."
)


@dataclass(frozen=True, slots=True)
class CompareOutcome:
    """Outcome of one tick run for one (seed, version) pair.

    ``pr_merged`` is the boolean signal the operator reads first in the
    A/B comparison (did this harness ship the seed?). ``response`` is
    the textual blob (PR description, error message, decision rationale)
    used as the judge input when ``--benchmark`` is set; absent
    benchmark mode it is purely diagnostic. ``error`` is ``None`` on a
    completed tick; on per-seed failure the comparison continues so the
    other seeds still produce rows.
    """

    pr_merged: bool
    cost_usd: float
    duration_s: float
    response: str = ""
    error: str | None = None


@dataclass(frozen=True, slots=True)
class CompareRow:
    """One (seed, version) cell of the A/B matrix."""

    seed: int
    version: str
    outcome: CompareOutcome
    judge_scores: JudgeScores = field(default_factory=JudgeScores)


@dataclass(frozen=True, slots=True)
class CompareReport:
    """One full A/B comparison sweep."""

    version_a: str
    version_b: str
    seeds: tuple[int, ...]
    target_repo: str
    benchmark: bool
    rows: tuple[CompareRow, ...]
    timestamp: str
    judges: tuple[str, ...] = ()


# DI seam types.
TickRunner = Callable[[str, int, str], CompareOutcome]
JudgeFactory = Callable[[str], ModelClient]


class ProductionTargetRefused(RuntimeError):
    """Raised when the safety gate refuses to run against the production target."""


def _default_now() -> str:
    return datetime.now(UTC).isoformat()


def _split_csv_ints(value: str) -> list[int]:
    """Parse a comma-separated integer list for ``--seeds``.

    Strips whitespace, drops empty entries (so ``"1,,2"`` == ``"1,2"``),
    rejects non-integers with ``argparse.ArgumentTypeError`` so the CLI
    surfaces the problem at parse time.
    """
    parts = [p.strip() for p in value.split(",") if p.strip()]
    if not parts:
        raise argparse.ArgumentTypeError(f"expected comma-separated integers, got {value!r}")
    out: list[int] = []
    for p in parts:
        try:
            out.append(int(p))
        except ValueError as exc:
            raise argparse.ArgumentTypeError(f"--seeds entry {p!r} is not an integer") from exc
    return out


def _split_csv(value: str) -> list[str]:
    """Parse a comma-separated string list for ``--judges``."""
    parts = [p.strip() for p in value.split(",") if p.strip()]
    if not parts:
        raise argparse.ArgumentTypeError(f"expected comma-separated list, got {value!r}")
    return parts


def _safe_filename(timestamp: str) -> str:
    return re.sub(r"[^A-Za-z0-9]+", "-", timestamp).strip("-")


# Bare ``owner/repo`` slug shape. Matches GitHub's allowed character
# set for both halves: alphanumerics, dots, hyphens, underscores.
# Anchored end-to-end so a stray prefix (URL scheme, hostname) or
# suffix (``.git``, trailing path segment) cannot satisfy the match.
_SLUG_RE: Final = re.compile(r"^[A-Za-z0-9._-]+/[A-Za-z0-9._-]+$")


def _validate_target_repo(target_repo: str | None) -> str:
    """Enforce the safety gate; return the validated bare slug.

    The validator is strictly shape-based: only the bare ``owner/repo``
    form is admitted. URLs, schemes, ``www.``/``github.com/``/``ssh://``
    /``git@`` prefixes, ``.git`` suffixes, trailing slashes, and any
    other path noise are rejected with an error pointing the operator
    at the canonical form. Once the shape gate passes, a case-insensitive
    compare against :data:`PRODUCTION_TARGET_REPO` blocks production-target
    mutations. The CLI layer translates the exception into a stderr
    message plus non-zero exit.

    Whitespace is stripped before validation: paste-accident leading or
    trailing spaces are recovered without weakening the shape gate.
    """
    if target_repo is None or not target_repo.strip():
        raise ProductionTargetRefused(
            "--target-repo is required; comparison must run against a dedicated test "
            f"target (NOT {PRODUCTION_TARGET_REPO!r}). Configure a test repo such as "
            "'aberson/void_furnace_calc_test' and re-run."
        )
    candidate = target_repo.strip()
    if candidate.lower().endswith(".git"):
        raise ProductionTargetRefused(
            f"--target-repo must be a bare owner/repo slug (e.g. "
            f"'aberson/void_furnace_calc_test'), not a URL. Drop the .git suffix. "
            f"Got: {target_repo!r}"
        )
    if _SLUG_RE.match(candidate) is None:
        raise ProductionTargetRefused(
            f"--target-repo must be a bare owner/repo slug (e.g. "
            f"'aberson/void_furnace_calc_test'), not a URL. "
            f"Got: {target_repo!r}"
        )
    if candidate.casefold() == PRODUCTION_TARGET_REPO.casefold():
        raise ProductionTargetRefused(
            f"refusing to run A/B comparison against the production target "
            f"{PRODUCTION_TARGET_REPO!r} (got {target_repo!r}): "
            f"tick mutations on production would race the live factory. "
            f"Use a dedicated test target (e.g. 'aberson/void_furnace_calc_test')."
        )
    return candidate


def _verify_versions_exist(versions: Iterable[str]) -> None:
    """Confirm each version has an on-disk ``harness/<version>/`` directory.

    Raises ``FileNotFoundError`` with a list of the missing versions so
    the CLI emits one composite error rather than one per version.
    """
    root = loader.harness_root()
    missing = [v for v in versions if not (root / v).is_dir()]
    if missing:
        raise FileNotFoundError(
            f"harness version(s) {missing!r} not found on disk under {root}; "
            f"run 'void_furnace harness list' to see available versions"
        )


def _checkout_pointer(version: str) -> None:
    """Atomically rewrite ``harness/CURRENT`` to point at ``version``.

    Mirrors :func:`void_furnace.harness.cli.cmd_checkout` but without
    the CLI's user-facing prints -- the comparison driver calls this
    repeatedly inside the run loop, where extra output would just
    clutter the operator's terminal.
    """
    root = loader.harness_root()
    root.mkdir(parents=True, exist_ok=True)
    pointer = root / loader.CURRENT_POINTER
    loader.atomic_write_text(pointer, f"{version}\n")


def _restore_pointer(saved: str | None, pointer_was_absent_pre_sweep: bool) -> None:
    """Restore ``harness/CURRENT`` to its pre-compare value.

    Called from the ``finally`` arm of the run loop so a mid-loop crash
    cannot strand the substrate on whichever version the comparison
    last checked out. Two cases:

      - ``pointer_was_absent_pre_sweep=True``: the pointer file did
        not exist on disk at sweep start. We remove the one we wrote
        so the substrate's catastrophe fallback path
        (:func:`loader._fallback_snapshot`) takes over on next
        ``current()``, matching the pre-compare behavior exactly.
      - ``pointer_was_absent_pre_sweep=False``: the pointer EXISTED
        pre-sweep, so we MUST end with the pointer present. ``saved``
        is the value we read at sweep start (when readable) or
        ``None`` if the pre-sweep read raised an OSError. In the
        ``None`` case we deliberately leave the last checked-out
        version in place rather than unlink: silently destroying the
        operator's CURRENT on a transient read failure would lose
        state the operator cannot recover.

    The two-argument form (``saved`` + ``pointer_was_absent_pre_sweep``)
    is the load-bearing safety contract: a single ``saved`` argument
    would conflate "no file" with "file unreadable", and a transient
    OSError on the pre-sweep read could weaponize into
    ``pointer.unlink()`` of a healthy pointer.
    """
    root = loader.harness_root()
    pointer = root / loader.CURRENT_POINTER
    if pointer_was_absent_pre_sweep:
        try:
            pointer.unlink()
        except FileNotFoundError:
            pass
        return
    if saved is None:
        # Pointer existed pre-sweep but the read errored. Leaving the
        # last-checked-out version in place is the lesser evil: the
        # operator can re-run ``harness checkout <intended>`` to fix it;
        # an ``unlink`` here would silently lose the pre-sweep state.
        logger.warning(
            "harness.compare.restore_skipped pointer_was_present_but_read_errored "
            "leaving last-checked-out version in place pointer=%s",
            pointer,
        )
        return
    loader.atomic_write_text(pointer, saved if saved.endswith("\n") else saved + "\n")


def _render_plan(
    version_a: str,
    version_b: str,
    seeds: list[int],
    target_repo: str,
    benchmark: bool,
) -> str:
    """Build the ``--dry-run`` plan text.

    Documents the exact (seed, version) order that the real run would
    execute so the operator can sanity-check before spending the cost.
    """
    lines: list[str] = []
    lines.append(f"plan: compare {version_a} vs {version_b}")
    lines.append(f"target_repo: {target_repo}")
    lines.append(f"benchmark: {benchmark}")
    lines.append(f"seeds: {seeds}")
    lines.append("")
    lines.append("order:")
    step = 1
    for seed in seeds:
        for version in (version_a, version_b):
            lines.append(f"  {step}. checkout {version} + tick on seed #{seed}")
            step += 1
    lines.append("")
    lines.append("(dry-run -- no ticks spawned, harness/CURRENT not touched)")
    return "\n".join(lines)


def _render_report_md(report: CompareReport) -> str:
    """Render :class:`CompareReport` as operator-facing markdown.

    Sections:
      1. Header (versions, target, timestamp, benchmark flag).
      2. Per-seed side-by-side table (one row per seed; columns for
         each version's pr_merged, cost, duration, judge mean).
      3. Per-version aggregate (totals across seeds).
    """
    lines: list[str] = []
    lines.append(f"# Harness compare: {report.version_a} vs {report.version_b}")
    lines.append("")

    lines.append("## Header")
    lines.append("")
    lines.append("| field | value |")
    lines.append("| --- | --- |")
    lines.append(f"| version_a | {report.version_a} |")
    lines.append(f"| version_b | {report.version_b} |")
    lines.append(f"| target_repo | {report.target_repo} |")
    lines.append(f"| timestamp | {report.timestamp} |")
    lines.append(f"| benchmark | {report.benchmark} |")
    lines.append(f"| n_seeds | {len(report.seeds)} |")
    if report.benchmark and report.judges:
        lines.append(f"| judges | {', '.join(report.judges)} |")
    lines.append("")

    by_seed: dict[int, dict[str, CompareRow]] = {}
    for row in report.rows:
        by_seed.setdefault(row.seed, {})[row.version] = row

    lines.append("## Per-seed comparison")
    lines.append("")
    header = [
        "seed",
        f"{report.version_a} pr_merged",
        f"{report.version_b} pr_merged",
        f"{report.version_a} cost_usd",
        f"{report.version_b} cost_usd",
        f"{report.version_a} duration_s",
        f"{report.version_b} duration_s",
    ]
    if report.benchmark:
        header.append(f"{report.version_a} judge_mean")
        header.append(f"{report.version_b} judge_mean")
    header.append("notes")
    lines.append("| " + " | ".join(header) + " |")
    lines.append("| " + " | ".join(["---"] * len(header)) + " |")
    for seed in report.seeds:
        cells: dict[str, CompareRow | None] = {
            report.version_a: by_seed.get(seed, {}).get(report.version_a),
            report.version_b: by_seed.get(seed, {}).get(report.version_b),
        }
        notes_parts: list[str] = []
        row_cells: list[str] = [str(seed)]
        for label in ("pr_merged", "cost_usd", "duration_s"):
            for ver in (report.version_a, report.version_b):
                r = cells[ver]
                if r is None:
                    row_cells.append("n/a")
                    continue
                if label == "pr_merged":
                    row_cells.append("yes" if r.outcome.pr_merged else "no")
                elif label == "cost_usd":
                    row_cells.append(f"{r.outcome.cost_usd:.4f}")
                else:
                    row_cells.append(f"{r.outcome.duration_s:.3f}")
        if report.benchmark:
            for ver in (report.version_a, report.version_b):
                r = cells[ver]
                if r is None:
                    row_cells.append("n/a")
                else:
                    row_cells.append(f"{r.judge_scores.mean:.2f}")
        for ver in (report.version_a, report.version_b):
            r = cells[ver]
            if r is not None and r.outcome.error:
                notes_parts.append(f"{ver}: {r.outcome.error}")
        row_cells.append("; ".join(notes_parts) if notes_parts else "")
        lines.append("| " + " | ".join(row_cells) + " |")
    lines.append("")

    lines.append("## Per-version aggregate")
    lines.append("")
    lines.append("| version | n_seeds | n_pr_merged | total_cost | mean_duration | n_errors |")
    lines.append("| --- | --- | --- | --- | --- | --- |")
    for version in (report.version_a, report.version_b):
        ver_rows = [r for r in report.rows if r.version == version]
        n_merged = sum(1 for r in ver_rows if r.outcome.pr_merged)
        total_cost = sum(r.outcome.cost_usd for r in ver_rows)
        if ver_rows:
            mean_dur = sum(r.outcome.duration_s for r in ver_rows) / len(ver_rows)
        else:
            mean_dur = 0.0
        n_errors = sum(1 for r in ver_rows if r.outcome.error is not None)
        lines.append(
            f"| {version} | {len(ver_rows)} | {n_merged} | {total_cost:.4f} | "
            f"{mean_dur:.3f} | {n_errors} |"
        )
    lines.append("")
    return "\n".join(lines)


def _row_to_jsonable(row: CompareRow) -> dict[str, object]:
    return {
        "seed": row.seed,
        "version": row.version,
        "pr_merged": row.outcome.pr_merged,
        "cost_usd": row.outcome.cost_usd,
        "duration_s": row.outcome.duration_s,
        "response": row.outcome.response,
        "error": row.outcome.error,
        "judge_scores": {
            "mean": row.judge_scores.mean,
            "scores": [
                {"judge": s.judge, "score": s.score, "rationale": s.rationale}
                for s in row.judge_scores.scores
            ],
        },
    }


def _render_report_jsonl(report: CompareReport) -> str:
    """Render :class:`CompareReport` as newline-delimited JSON.

    One ``{"kind": "header", ...}`` line followed by one
    ``{"kind": "row", ...}`` per (seed, version) pair. Mirrors the M7
    benchmark report's JSONL shape.
    """
    lines: list[str] = []
    header = {
        "kind": "header",
        "version_a": report.version_a,
        "version_b": report.version_b,
        "seeds": list(report.seeds),
        "target_repo": report.target_repo,
        "benchmark": report.benchmark,
        "judges": list(report.judges),
        "timestamp": report.timestamp,
        "n_rows": len(report.rows),
    }
    # ``allow_nan=False`` so a degenerate ``NaN`` / ``Inf`` cost signal
    # raises at serialization rather than emitting literal ``NaN`` /
    # ``Infinity`` tokens that strict JSON parsers (jq, JavaScript's
    # JSON.parse, etc.) reject. The caller surfaces the error; the
    # operator fixes the offending tick row upstream.
    lines.append(json.dumps(header, sort_keys=True, allow_nan=False))
    for row in report.rows:
        payload = {"kind": "row", **_row_to_jsonable(row)}
        lines.append(json.dumps(payload, sort_keys=True, allow_nan=False))
    return "\n".join(lines) + "\n"


def run(
    version_a: str,
    version_b: str,
    seeds: list[int],
    target_repo: str,
    *,
    benchmark: bool = False,
    judges: list[str] | None = None,
    tick_runner: TickRunner,
    judge_client_factory: JudgeFactory | None = None,
    now: Callable[[], str] | None = None,
) -> CompareReport:
    """Execute the A/B comparison sweep and return a :class:`CompareReport`.

    Wraps the per-seed loop in ``try/finally`` so the operator's original
    ``harness/CURRENT`` is restored even when ``tick_runner`` raises.
    Per-seed failures are caught and recorded as a row with
    ``outcome.error != None``; the sweep continues so the operator sees
    a full A/B matrix rather than a partial one.

    The safety gate runs FIRST so production-target requests fail before
    any pointer mutation. Version existence is validated next so a typo
    in ``--vA`` does not strand the substrate after the first checkout.
    """
    target_repo = _validate_target_repo(target_repo)
    _verify_versions_exist([version_a, version_b])

    if now is None:
        now = _default_now
    timestamp = now()
    judge_list = list(judges) if judges else []

    root = loader.harness_root()
    # Pre-sweep pointer snapshot. Strict-read so the finally arm can
    # distinguish "file absent" from "file present but read errored":
    # ``read_current_pointer_strict`` raises on IO errors and returns
    # None ONLY when the file is genuinely absent; an empty file raises
    # ValueError. Either silent-None substitute would risk unlinking
    # the operator's healthy CURRENT on a transient OSError.
    saved_pointer: str | None
    pointer_was_absent_pre_sweep: bool
    try:
        saved_pointer = loader.read_current_pointer_strict(root)
        pointer_was_absent_pre_sweep = saved_pointer is None
    except OSError as exc:
        # The pointer EXISTS but cannot be read. Restoration must NOT
        # unlink -- treat the pointer as present (so finally writes
        # through `_restore_pointer(None, pointer_was_absent_pre_sweep=False)`
        # which is the "leave in place" branch).
        logger.warning(
            "harness.compare.pre_sweep_read_failed pointer_existed_but_read_errored "
            "root=%s error=%s",
            root,
            exc,
        )
        saved_pointer = None
        pointer_was_absent_pre_sweep = False
    except ValueError as exc:
        # Empty pointer file -- preserve it as empty (best the operator
        # can recover with: re-run ``harness checkout`` against the
        # intended version after the sweep).
        logger.warning(
            "harness.compare.pre_sweep_empty_pointer root=%s error=%s",
            root,
            exc,
        )
        saved_pointer = None
        pointer_was_absent_pre_sweep = False

    rows: list[CompareRow] = []
    original_exc: BaseException | None = None
    try:
        for seed in seeds:
            for version in (version_a, version_b):
                _checkout_pointer(version)
                try:
                    outcome = tick_runner(version, seed, target_repo)
                except Exception as exc:  # noqa: BLE001 -- sweep continues
                    logger.warning(
                        "harness.compare.tick_failed",
                        extra={
                            "seed": seed,
                            "version": version,
                            "error": str(exc),
                        },
                    )
                    outcome = CompareOutcome(
                        pr_merged=False,
                        cost_usd=0.0,
                        duration_s=0.0,
                        response="",
                        error=f"{type(exc).__name__}: {exc}",
                    )

                scores = JudgeScores()
                if benchmark and outcome.error is None and judge_list:
                    try:
                        scores = judge_score(
                            prompt=f"seed #{seed} on harness {version}",
                            response=outcome.response,
                            judges=judge_list,
                            judge_rubric=_DEFAULT_JUDGE_RUBRIC,
                            role="compare",
                            judge_client_factory=judge_client_factory,
                        )
                    except Exception as exc:  # noqa: BLE001 -- judging is best-effort
                        logger.warning(
                            "harness.compare.judge_failed",
                            extra={
                                "seed": seed,
                                "version": version,
                                "error": str(exc),
                            },
                        )
                rows.append(
                    CompareRow(
                        seed=seed,
                        version=version,
                        outcome=outcome,
                        judge_scores=scores,
                    )
                )
    except BaseException as exc:  # noqa: BLE001 -- preserve original to re-raise
        # Capture the in-flight exception so the finally arm can defer
        # to it instead of letting a restoration failure mask the cause.
        original_exc = exc
        raise
    finally:
        # A failure inside `_restore_pointer` (e.g. `atomic_write_text`
        # exhausts disk space) must NOT replace whatever exception was
        # already propagating. Log loudly; only re-raise restoration's
        # exception when nothing else is in flight.
        try:
            _restore_pointer(saved_pointer, pointer_was_absent_pre_sweep)
        except Exception as restore_exc:  # noqa: BLE001 -- last-resort safety net
            logger.exception(
                "harness.compare.restore_failed saved=%r absent_pre_sweep=%s",
                saved_pointer,
                pointer_was_absent_pre_sweep,
            )
            if original_exc is None:
                raise restore_exc from None

    return CompareReport(
        version_a=version_a,
        version_b=version_b,
        seeds=tuple(seeds),
        target_repo=target_repo,
        benchmark=benchmark,
        rows=tuple(rows),
        timestamp=timestamp,
        judges=tuple(judge_list),
    )


def _resolve_output_dir(cli_value: str | None, timestamp: str) -> Path:
    if cli_value:
        return Path(cli_value)
    safe = _safe_filename(timestamp)
    return loader.harness_root() / "_tmp" / f"compare-{safe}"


def _extract_pr_merged(ticks_path: Path, run_id: str, issue_number: int) -> bool:
    """Scan ``ticks.jsonl`` for a successful auto-merge row in this run.

    The orchestrator stamps the dispatched tick row for an auto-merge
    action with the workflow's outcome literal in ``auto_merge_outcome``.
    Only ``"MERGED"`` represents a successful squash-merge; every other
    literal (``ALREADY_MERGED_NOOP``, ``CI_PENDING_NOOP``,
    ``REVERTED_TO_NEEDS_FIX``, ``MERGE_FAIL``) means no merge happened
    on this tick. We also require ``decision == "dispatched"`` so a
    ``subprocess-unkillable`` / ``ceiling-*`` row doesn't sneak through.

    Filtered by ``run_id`` so unrelated rows the production timer may
    append between sweep boundaries cannot satisfy the match.

    Fail-closed on missing ``auto_merge_outcome``: pre-feature rows
    (or non-auto-merge actions wrongly tagged) report ``False``. Best
    effort -- a malformed row is silently skipped.
    """
    if not ticks_path.exists():
        return False
    try:
        with ticks_path.open("r", encoding="utf-8") as fh:
            for line in fh:
                stripped = line.strip()
                if not stripped:
                    continue
                try:
                    row = json.loads(stripped)
                except json.JSONDecodeError:
                    continue
                if not isinstance(row, dict):
                    continue
                if row.get("run_id") != run_id:
                    continue
                if row.get("action") != "auto-merge":
                    continue
                if row.get("decision") != "dispatched":
                    continue
                if row.get("auto_merge_outcome") != "MERGED":
                    continue
                # Sanity check: the row's issue_number (when present)
                # should match the pinned issue. We don't require it --
                # the orchestrator does not always populate the field
                # on auto-merge rows when the linked-issue lookup fails.
                row_issue = row.get("issue_number")
                if row_issue is not None and row_issue != issue_number:
                    continue
                return True
    except OSError:
        return False
    return False


def _extract_cost_usd(cost_ledger_path: Path, run_id: str) -> float:
    """Sum ``usd_signal`` from cost-ledger rows for this run.

    Mirrors :func:`void_furnace.orchestrator._cost_for_issue` minus the
    per-issue filter -- ``run_id`` already uniquely identifies the
    pinned tick. ``usd_signal`` is the canonical field name (see
    :mod:`void_furnace.cost`'s module docstring -- never ``usd_est`` or
    ``usd``).
    """
    if not cost_ledger_path.exists():
        return 0.0
    total = 0.0
    try:
        with cost_ledger_path.open("r", encoding="utf-8") as fh:
            for line in fh:
                stripped = line.strip()
                if not stripped:
                    continue
                try:
                    row = json.loads(stripped)
                except json.JSONDecodeError:
                    continue
                if not isinstance(row, dict):
                    continue
                if row.get("run_id") != run_id:
                    continue
                signal = row.get("usd_signal")
                if isinstance(signal, int | float) and not isinstance(signal, bool):
                    total += float(signal)
    except OSError:
        return 0.0
    return total


def _default_tick_runner(version: str, seed: int, target_repo: str) -> CompareOutcome:
    """Production default ``tick_runner`` -- runs one PINNED orchestrator tick.

    Builds a :class:`void_furnace.config.Config` with ``VF_TARGET_REPO``
    pointing at the operator's test target, runs one orchestrator tick
    pinned to the seed issue via
    :func:`void_furnace.orchestrator.tick_for_issue`, then reads back
    telemetry from the run's ``ticks.jsonl`` + ``cost_ledger.jsonl`` to
    synthesize a :class:`CompareOutcome`:

      - ``pr_merged``: True iff ``ticks.jsonl`` contains a row for this
        ``run_id`` whose ``action == "auto-merge"`` AND
        ``decision == "dispatched"`` AND
        ``auto_merge_outcome == "MERGED"``. The outcome filter avoids
        overcounting ``CI_PENDING_NOOP`` / ``REVERTED_TO_NEEDS_FIX`` /
        ``MERGE_FAIL`` / ``ALREADY_MERGED_NOOP`` as merged. See
        :func:`_extract_pr_merged`.
      - ``cost_usd``: sum of ``usd_signal`` across all
        ``cost_ledger.jsonl`` rows tagged with this ``run_id``. See
        :func:`_extract_cost_usd`.
      - ``duration_s``: wall-clock time spanning the orchestrator tick
        invocation.
      - ``error``: non-None when the tick raised, or when it returned a
        non-zero exit code.

    This is the production seam M11 exercises; unit tests pass their own
    stub so they never spawn a real tick.
    """
    # Local imports keep CLI parse-time fast and avoid importing the
    # orchestrator (which transitively imports gh / claude_code) when
    # tests inject a stub tick_runner.
    import time

    from void_furnace.config import Config
    from void_furnace.orchestrator import tick_for_issue

    config = Config.from_env(overrides={"VF_TARGET_REPO": target_repo})
    config.ensure_dirs()
    t0 = time.perf_counter()
    run_id: str | None = None
    skip_reason: str | None = None
    rc = 0
    try:
        rc, run_id, skip_reason = tick_for_issue(config, seed)
    except Exception as exc:  # noqa: BLE001 -- surfaced to caller via outcome
        return CompareOutcome(
            pr_merged=False,
            cost_usd=0.0,
            duration_s=time.perf_counter() - t0,
            response="",
            error=f"{type(exc).__name__}: {exc}",
        )
    duration = time.perf_counter() - t0

    pr_merged = False
    cost_usd = 0.0
    if run_id is not None:
        try:
            pr_merged = _extract_pr_merged(config.ticks_path, run_id, seed)
        except Exception as exc:  # noqa: BLE001 -- telemetry read is best-effort
            logger.warning(
                "harness.compare.extract_pr_merged_failed",
                extra={"run_id": run_id, "error": str(exc)},
            )
        try:
            cost_usd = _extract_cost_usd(config.cost_ledger_path, run_id)
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "harness.compare.extract_cost_failed",
                extra={"run_id": run_id, "error": str(exc)},
            )

    response = (
        f"version={version} seed=#{seed} target={target_repo} "
        f"tick_exit_code={rc} run_id={run_id} pr_merged={pr_merged} cost_usd={cost_usd:.4f} "
        f"skip_reason={skip_reason}"
    )
    # Surface skip-reason as the row's ``error`` column so the operator
    # can distinguish a clean noop from a silent dispatch failure. A
    # non-None ``skip_reason`` ALWAYS wins over the exit-code mapping
    # because pinned no-ops legitimately exit 0.
    if skip_reason is not None:
        error: str | None = skip_reason
    elif rc != 0:
        error = f"tick exited with code {rc}"
    else:
        error = None
    return CompareOutcome(
        pr_merged=pr_merged,
        cost_usd=cost_usd,
        duration_s=duration,
        response=response,
        error=error,
    )


def run_from_args(
    args: argparse.Namespace,
    *,
    tick_runner: TickRunner | None = None,
    judge_client_factory: JudgeFactory | None = None,
    stdout: Any = None,
    now: Callable[[], str] | None = None,
) -> int:
    """Execute the ``harness compare`` CLI and return a process exit code.

    Tests inject ``tick_runner`` + ``judge_client_factory`` to keep the
    sweep stub-driven. Production callers omit both kwargs and get the
    real production behavior.

    Exit codes:
      - 0: success (sweep completed, outputs written), OR ``--dry-run``
        printed a plan.
      - 2: safety-gate refusal, missing version, or invalid args.
    """
    if stdout is None:
        stdout = sys.stdout

    seeds: list[int] = list(args.seeds)
    target_repo: str | None = args.target_repo
    version_a: str = args.version_a
    version_b: str = args.version_b
    benchmark: bool = bool(getattr(args, "benchmark", False))
    dry_run: bool = bool(getattr(args, "dry_run", False))
    judges: list[str] = list(getattr(args, "judges", None) or [])

    try:
        target_repo = _validate_target_repo(target_repo)
    except ProductionTargetRefused as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2

    # Version-existence check runs BEFORE the dry-run exit so a typo'd
    # ``--vA`` fails loudly instead of printing a plan listing checkout
    # steps for a non-existent version.
    try:
        _verify_versions_exist([version_a, version_b])
    except FileNotFoundError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2

    if dry_run:
        print(_render_plan(version_a, version_b, seeds, target_repo, benchmark), file=stdout)
        return 0

    if benchmark and not judges:
        print(
            "error: --benchmark requires --judges (comma-separated 'provider/model_id')",
            file=sys.stderr,
        )
        return 2

    # When ``--output-dir`` is operator-supplied, refuse to clobber an
    # existing directory. The auto-timestamp default keeps
    # ``exist_ok=True`` because the microsecond-precision suffix means
    # collisions are practically impossible there.
    operator_supplied_output = args.output_dir is not None
    output_dir_path = _resolve_output_dir(args.output_dir, "PENDING")
    if operator_supplied_output and output_dir_path.exists():
        print(
            f"error: --output-dir {output_dir_path} already exists; refusing to "
            f"clobber prior compare outputs. Re-run with a different path "
            f"(or omit --output-dir to use the auto-timestamped default).",
            file=sys.stderr,
        )
        return 2

    if tick_runner is None:
        tick_runner = _default_tick_runner

    report = run(
        version_a=version_a,
        version_b=version_b,
        seeds=seeds,
        target_repo=target_repo,
        benchmark=benchmark,
        judges=judges,
        tick_runner=tick_runner,
        judge_client_factory=judge_client_factory,
        now=now,
    )

    output_dir = _resolve_output_dir(args.output_dir, report.timestamp)
    if operator_supplied_output:
        # Re-check just before mkdir to close the (small) race between
        # the pre-flight check above and the actual write. exist_ok=False
        # is the safety contract for operator-supplied paths.
        output_dir.mkdir(parents=True, exist_ok=False)
    else:
        output_dir.mkdir(parents=True, exist_ok=True)
    md_path = output_dir / "report.md"
    jsonl_path = output_dir / "scores.jsonl"
    md_path.write_text(_render_report_md(report), encoding="utf-8")
    jsonl_path.write_text(_render_report_jsonl(report), encoding="utf-8")

    n_merged = sum(1 for r in report.rows if r.outcome.pr_merged)
    print(
        f"compare complete: {len(seeds)} seeds x 2 versions = {len(report.rows)} ticks, "
        f"{n_merged} merged, output at {output_dir}",
        file=stdout,
    )
    return 0


def cmd_compare(args: argparse.Namespace) -> int:
    """Argparse handler for ``void_furnace harness compare``."""
    return run_from_args(args)


def register_subparser(harness_sub: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    """Attach the ``compare`` subparser to the ``harness`` subparser tree.

    Called from :func:`void_furnace.harness.cli.register_subparsers` so
    the parent dispatcher owns subparser layout end-to-end.
    """
    compare_p = harness_sub.add_parser(
        "compare",
        help="A/B compare two harness versions on the same seeds (dedicated test target only)",
    )
    compare_p.add_argument("version_a", type=str, help="First harness version (e.g. v0)")
    compare_p.add_argument("version_b", type=str, help="Second harness version (e.g. v1)")
    compare_p.add_argument(
        "--seeds",
        required=True,
        type=_split_csv_ints,
        help="Comma-separated seed issue numbers (e.g. '49' or '49,50')",
    )
    compare_p.add_argument(
        "--target-repo",
        dest="target_repo",
        required=True,
        type=str,
        help=(
            "Dedicated test target repo (e.g. 'aberson/void_furnace_calc_test'). "
            f"Refuses {PRODUCTION_TARGET_REPO!r}: tick mutations on production would "
            "race the live factory."
        ),
    )
    compare_p.add_argument(
        "--benchmark",
        action="store_true",
        help="Also score each tick's outcome with LLM-as-judge (requires --judges)",
    )
    compare_p.add_argument(
        "--judges",
        type=_split_csv,
        default=None,
        help=(
            "Comma-separated 'provider/model_id' judge specs (e.g. "
            "'anthropic_cli/claude-sonnet-4-6'). Required with --benchmark."
        ),
    )
    compare_p.add_argument(
        "--dry-run",
        dest="dry_run",
        action="store_true",
        help="Print the plan (seed/version order, target repo) and exit; spawn no ticks",
    )
    compare_p.add_argument(
        "--output-dir",
        dest="output_dir",
        type=str,
        default=None,
        help=(
            "Where to write report.md + scores.jsonl. Defaults to "
            "harness/_tmp/compare-<timestamp>/."
        ),
    )
    compare_p.set_defaults(func=cmd_compare)


__all__ = [
    "CompareOutcome",
    "CompareReport",
    "CompareRow",
    "ProductionTargetRefused",
    "cmd_compare",
    "register_subparser",
    "run",
    "run_from_args",
]
