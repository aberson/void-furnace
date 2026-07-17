"""Inventory recent benchmark + compare runs under ``harness/_tmp/``.

Phase M-late ML2 (#121). The ``3_Benchmarks.py`` page renders the
output of this module. The benchmark CLI (Phase M Step M7) writes
``harness/_tmp/benchmark-<ts>/{report.md,scores.jsonl}`` and the
compare CLI (Phase M Step M10) writes a parallel
``harness/_tmp/compare-<ts>/{report.md,scores.jsonl}``. Operators want
an in-product view of "what did I just run + what did it cost"
without shelling into the substrate.

Pure-read: globs the two directory prefixes, reads each ``report.md``
header table, and returns immutable :class:`BenchmarkRun` records
sorted newest-first. Null-tolerant on every IO path -- missing
``report.md``, malformed header, empty ``_tmp/`` all degrade to a
partial-but-renderable record so the page never crashes on operator
substrate.

The header parser is regex-based per field rather than a full
markdown-table parser. The producing format (:func:`void_furnace.benchmark.report.render`
+ :func:`void_furnace.harness.compare._render_report_md`) writes one
``| field | value |`` row per metadata key; we read those rows back
defensively (a malformed cell on one field doesn't poison the others).

NOTE: this module MUST NOT import streamlit -- enforced by
``tests/test_void_furnace_ui/test_no_streamlit_in_services.py``.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal

logger = logging.getLogger(__name__)


# Default cap on rendered rows. The page passes ``limit=20`` per plan
# §5; tests can override. The cap matches the autorefresh comment in
# plan §8 risks: keep the per-render glob bounded.
_DEFAULT_LIMIT = 20


# Header table is rendered by the producer as ``| field | value |`` rows.
# Match a single such row and capture the key + value cells, stripping
# surrounding whitespace.
_HEADER_ROW_RE = re.compile(r"^\s*\|\s*(?P<key>[^|]+?)\s*\|\s*(?P<value>[^|]*?)\s*\|\s*$")


# Aggregate-section row that carries total_cost. Both producers append a
# ``## Per-model aggregate`` (benchmark) / ``## Per-version aggregate``
# (compare) section whose rows include a ``total_cost`` cell. We sum
# across all rows to derive the run-level total.
_AGGREGATE_HEADER_RE = re.compile(r"^\|\s*(?:model|version)\s*\|", re.IGNORECASE | re.MULTILINE)


@dataclass(frozen=True)
class BenchmarkRun:
    """One benchmark or compare run discovered under ``harness/_tmp/``.

    Fields mirror the parsed ``report.md`` header. ``role`` /
    ``mean_score`` are benchmark-only (None for ``kind="compare"``);
    ``models`` / ``judges`` are benchmark-only and empty tuples for
    compare. ``started_at`` is the producer-written timestamp when
    parsable, else directory mtime as an ISO8601 UTC string.
    """

    id: str
    kind: Literal["benchmark", "compare"]
    started_at: str
    role: str | None
    models: tuple[str, ...]
    judges: tuple[str, ...]
    n_rows: int
    mean_score: float | None
    total_cost: float | None
    report_path: Path


def _mtime_iso(path: Path) -> str:
    """Return ``path``'s mtime as a UTC ISO8601 string; ``""`` on stat failure.

    Used as fallback when the report header is absent / malformed. The
    page renders the result string verbatim; an empty string degrades
    to ``"—"`` at the page layer.
    """
    try:
        mtime = path.stat().st_mtime
    except OSError:
        return ""
    return datetime.fromtimestamp(mtime, UTC).isoformat()


def _parse_header_table(body: str) -> dict[str, str]:
    """Parse the leading ``## Header`` table into a dict.

    Stops at the first non-header-row line after the section opens, so
    the per-row matrix that follows the header doesn't pollute the
    dict. Robust to trailing-blank lines and the ``| --- | --- |``
    separator row (the separator's value cell is ``---`` which we
    discard via the ``key in ("---",)`` check).

    Returns ``{}`` if no ``## Header`` section is found.
    """
    lines = body.splitlines()
    header_idx: int | None = None
    for i, line in enumerate(lines):
        if line.strip().lower() == "## header":
            header_idx = i
            break
    if header_idx is None:
        return {}

    fields: dict[str, str] = {}
    in_table = False
    for line in lines[header_idx + 1 :]:
        stripped = line.strip()
        if not stripped:
            if in_table:
                break
            continue
        if stripped.startswith("##"):
            break
        m = _HEADER_ROW_RE.match(stripped)
        if m is None:
            if in_table:
                break
            continue
        in_table = True
        key = m.group("key").strip()
        value = m.group("value").strip()
        # Skip header / separator rows. The first table row is
        # ``| field | value |`` (col headings) and the next is
        # ``| --- | --- |``. Neither is a real key/value pair.
        if key.lower() == "field" and value.lower() == "value":
            continue
        if set(key) <= {"-"} or set(value) <= {"-"}:
            continue
        fields[key.lower()] = value
    return fields


def _split_csv(value: str) -> tuple[str, ...]:
    """Split a ``"a, b, c"`` string into a stripped tuple; ``()`` on empty."""
    if not value.strip():
        return ()
    return tuple(p.strip() for p in value.split(",") if p.strip())


def _parse_int(value: str) -> int | None:
    """Coerce a possibly-noisy cell to int; ``None`` on parse failure."""
    try:
        return int(value.strip())
    except (ValueError, AttributeError):
        return None


def _parse_aggregate_total_cost(body: str) -> float | None:
    """Sum the ``total_cost`` column across the aggregate-section rows.

    Both producers write an aggregate table whose first column is
    ``model`` (benchmark) or ``version`` (compare). The ``total_cost``
    cell is rendered with 4 decimal digits. We locate the aggregate
    table by its leading header row, walk subsequent rows, and sum
    the total_cost column.

    Returns ``None`` when:
      - The aggregate header isn't found at all.
      - The header is found but the table has no parseable cost cells.

    Returns ``0.0`` only when the table exists and every row's cost
    parsed to 0.0 (a real all-zero sweep).
    """
    lines = body.splitlines()
    header_idx: int | None = None
    cost_col: int | None = None
    for i, line in enumerate(lines):
        m = _AGGREGATE_HEADER_RE.match(line)
        if m is None:
            continue
        # Found a header row. Parse the columns to find total_cost.
        cells = [c.strip() for c in line.strip().strip("|").split("|")]
        for col_idx, name in enumerate(cells):
            if name.lower() == "total_cost":
                cost_col = col_idx
                header_idx = i
                break
        if header_idx is not None:
            break
    if header_idx is None or cost_col is None:
        return None

    total: float = 0.0
    saw_any = False
    for line in lines[header_idx + 1 :]:
        stripped = line.strip()
        if not stripped:
            break
        if stripped.startswith("##"):
            break
        if not stripped.startswith("|"):
            break
        cells = [c.strip() for c in stripped.strip("|").split("|")]
        # Skip the ``| --- | --- |`` separator.
        if cells and set(cells[0]) <= {"-"}:
            continue
        if cost_col >= len(cells):
            continue
        try:
            total += float(cells[cost_col])
            saw_any = True
        except ValueError:
            continue
    if not saw_any:
        return None
    return total


def _parse_aggregate_mean_score(body: str, *, kind: str) -> float | None:
    """Mean of the ``mean_score`` column from the per-model aggregate.

    Benchmark-only (compare's aggregate uses ``mean_duration`` not
    ``mean_score``). Returns ``None`` when the column isn't present
    (compare reports, or a benchmark with no rows).

    ``kind`` gates the parse explicitly. Today compare's aggregate has
    no ``mean_score`` column, so feeding a compare body returns ``None``
    "by accident". If a future producer change appends ``mean_score`` to
    compare's aggregate (e.g. cross-version judge scoring), the kind
    gate ensures we still return ``None`` for ``kind="compare"`` rather
    than silently polluting ``BenchmarkRun.mean_score`` for compare runs
    -- ``mean_score`` is a benchmark concept by contract.

    Per plan §5 lines 161-162, we read this from the header aggregate
    rather than recomputing from per-row scores -- the producer has
    already done the error-row exclusion.
    """
    if kind != "benchmark":
        return None
    lines = body.splitlines()
    header_idx: int | None = None
    score_col: int | None = None
    for i, line in enumerate(lines):
        m = _AGGREGATE_HEADER_RE.match(line)
        if m is None:
            continue
        cells = [c.strip() for c in line.strip().strip("|").split("|")]
        for col_idx, name in enumerate(cells):
            if name.lower() == "mean_score":
                score_col = col_idx
                header_idx = i
                break
        if header_idx is not None:
            break
    if header_idx is None or score_col is None:
        return None

    values: list[float] = []
    for line in lines[header_idx + 1 :]:
        stripped = line.strip()
        if not stripped:
            break
        if stripped.startswith("##"):
            break
        if not stripped.startswith("|"):
            break
        cells = [c.strip() for c in stripped.strip("|").split("|")]
        if cells and set(cells[0]) <= {"-"}:
            continue
        if score_col >= len(cells):
            continue
        try:
            values.append(float(cells[score_col]))
        except ValueError:
            continue
    if not values:
        return None
    return sum(values) / len(values)


def _parse_run_dir(
    run_dir: Path,
    kind: Literal["benchmark", "compare"],
) -> BenchmarkRun:
    """Build one :class:`BenchmarkRun` from a directory under ``_tmp/``.

    Null-tolerant: missing report.md OR malformed contents both yield a
    record whose ``id`` + ``kind`` + ``started_at`` (from mtime) are
    set, with all parsed-from-report fields as their absence-marker
    defaults (``None`` / ``()`` / ``0``). This lets the operator see
    "yes the directory exists" even if the producer crashed mid-write.
    """
    report_path = run_dir / "report.md"
    started_at = _mtime_iso(run_dir)

    body = ""
    if report_path.exists():
        try:
            body = report_path.read_text(encoding="utf-8")
        except OSError as exc:
            logger.warning(
                "benchmark_inventory.read_failed",
                extra={"path": str(report_path), "error": str(exc)},
            )
            body = ""

    if not body:
        return BenchmarkRun(
            id=run_dir.name,
            kind=kind,
            started_at=started_at,
            role=None,
            models=(),
            judges=(),
            n_rows=0,
            mean_score=None,
            total_cost=None,
            report_path=report_path,
        )

    fields = _parse_header_table(body)
    # Timestamp: prefer the producer-stamped value (matches
    # BenchmarkReport.timestamp / CompareReport.timestamp), fall back
    # to directory mtime.
    ts = fields.get("timestamp", "").strip()
    if ts:
        started_at = ts

    role = fields.get("role") or None
    models = _split_csv(fields.get("models", ""))
    judges = _split_csv(fields.get("judges", ""))
    # Compare reports don't have an n_rows row; they use n_seeds.
    n_rows_raw = fields.get("n_rows") or fields.get("n_seeds") or ""
    n_rows = _parse_int(n_rows_raw) or 0

    total_cost = _parse_aggregate_total_cost(body)
    mean_score = _parse_aggregate_mean_score(body, kind=kind)

    return BenchmarkRun(
        id=run_dir.name,
        kind=kind,
        started_at=started_at,
        role=role,
        models=models,
        judges=judges,
        n_rows=n_rows,
        mean_score=mean_score,
        total_cost=total_cost,
        report_path=report_path,
    )


def collect_benchmark_runs(
    harness_root: Path, limit: int = _DEFAULT_LIMIT
) -> tuple[BenchmarkRun, ...]:
    """Return up to ``limit`` recent benchmark + compare runs, newest-first.

    Args:
        harness_root: Absolute path to the ``harness/`` directory. The
            ``_tmp/`` subdirectory holds ``benchmark-*/`` +
            ``compare-*/`` per the producer CLIs.
        limit: Max records to return. Defaults to ``20``; pages may
            pass a smaller value for compact widgets.

    Returns:
        Tuple of :class:`BenchmarkRun` sorted by ``started_at`` desc
        (newest first). Empty tuple when ``harness_root/_tmp/`` doesn't
        exist or has no matching subdirectories.
    """
    tmp_dir = harness_root / "_tmp"
    if not tmp_dir.exists() or not tmp_dir.is_dir():
        return ()

    runs: list[BenchmarkRun] = []
    for prefix, kind in (("benchmark-*", "benchmark"), ("compare-*", "compare")):
        for entry in tmp_dir.glob(prefix):
            if not entry.is_dir():
                continue
            try:
                runs.append(_parse_run_dir(entry, kind))  # type: ignore[arg-type]
            except Exception as exc:  # pragma: no cover -- defensive
                logger.warning(
                    "benchmark_inventory.parse_failed",
                    extra={"path": str(entry), "error": str(exc)},
                )
                continue

    # Sort newest-first. Empty-string started_at (mtime + report both
    # failed) sorts to the end of the desc list, which is what we want.
    runs.sort(key=lambda r: r.started_at, reverse=True)
    return tuple(runs[:limit])
