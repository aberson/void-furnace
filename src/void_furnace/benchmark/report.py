"""Benchmark report rendering (Phase M Step M7).

Two output formats:

  - :func:`render` -- human-facing markdown with three sections:
    header table, per-row matrix, per-model aggregate summary.
  - :func:`render_jsonl` -- machine-readable newline-delimited JSON
    consumed by Phase N's autoresearch. One row per
    :class:`BenchmarkRow`; ``judge_scores`` is nested as an object.

Both formats are pure functions of a :class:`BenchmarkReport` -- no I/O.
The CLI handles file writes.
"""

from __future__ import annotations

import json
from dataclasses import dataclass

from void_furnace.benchmark.runner import VERDICT_ROLES, BenchmarkReport, BenchmarkRow


def _fmt_float(x: float, ndigits: int = 4) -> str:
    """Render a float with a stable number of digits.

    The benchmark report is a comparison surface; consistent precision
    keeps eyeballed deltas trustworthy. ``ndigits=4`` matches the
    cost-ledger field's natural precision (cents-per-mil-token).
    """
    return f"{x:.{ndigits}f}"


def _escape_md_cell(text: str) -> str:
    """Make ``text`` safe to drop into a markdown table cell.

    Replaces pipes (which would split the cell) and line-ending
    characters (which would break the row) with their escaped
    equivalents. Both ``\\n`` and ``\\r`` are collapsed to a single
    space so Windows-origin (CRLF) model responses render cleanly.
    """
    return text.replace("|", "\\|").replace("\r", " ").replace("\n", " ").strip()


def _is_verdict_report(report: BenchmarkReport) -> bool:
    """True for a verdict role (triage + validator aliases) whose PRIMARY
    metric is deterministic verdict accuracy, not the LLM-judge mean.

    Keyed off ``report.role`` (a single source of truth via
    :data:`void_furnace.benchmark.runner.VERDICT_ROLES`) rather than sniffing
    the rows, so the accuracy section renders even for a run where every row
    errored (all ``verdict_correct`` None) -- the operator still sees the empty
    denominator instead of a silently-dropped section.
    """
    return report.role in VERDICT_ROLES


def _fmt_verdict_cell(value: bool | None) -> str:
    """Render a per-row ``verdict_correct`` / ``parse_ok`` cell.

    ``True`` -> ``yes``, ``False`` -> ``no``, ``None`` (not
    deterministically scored -- an errored row or a verdict entry with no
    ``expected_outcome``) -> empty cell, matching the ``error`` column's
    blank-on-absent convention.
    """
    if value is None:
        return ""
    return "yes" if value else "no"


@dataclass(frozen=True, slots=True)
class _ModelAggregate:
    """Aggregate stats for one model across the full sweep.

    Used internally by :func:`render` to construct the per-model
    summary table; not part of the public API (Phase N consumers
    re-derive these from the JSONL rows).
    """

    model: str
    n_prompts: int
    mean_score: float
    total_cost: float
    mean_latency: float
    n_errors: int


def _aggregate_by_model(report: BenchmarkReport) -> list[_ModelAggregate]:
    """Group rows by model and compute per-model aggregates.

    Iteration order matches ``report.models`` so the table column order
    matches the operator's CLI input. Rows with ``error != None`` are
    excluded from the mean-score and mean-latency calculations
    (a 0.0 from an error path would skew the comparison), but counted
    via ``n_errors`` so the operator can see them.
    """
    by_model: dict[str, list[BenchmarkRow]] = {m: [] for m in report.models}
    for row in report.rows:
        by_model.setdefault(row.model, []).append(row)

    out: list[_ModelAggregate] = []
    for model in report.models:
        rows = by_model.get(model, [])
        ok_rows = [r for r in rows if r.error is None]
        n_errors = len(rows) - len(ok_rows)
        if ok_rows:
            mean_score = sum(r.judge_scores.mean for r in ok_rows) / len(ok_rows)
            mean_latency = sum(r.latency_s for r in ok_rows) / len(ok_rows)
        else:
            mean_score = 0.0
            mean_latency = 0.0
        total_cost = sum(r.cost_usd for r in rows)
        out.append(
            _ModelAggregate(
                model=model,
                n_prompts=len(rows),
                mean_score=mean_score,
                total_cost=total_cost,
                mean_latency=mean_latency,
                n_errors=n_errors,
            )
        )
    return out


@dataclass(frozen=True, slots=True)
class _VerdictAggregate:
    """Per-model deterministic verdict accuracy for a verdict-role report.

    ``accuracy`` (fraction of scored rows where the production parser extracted
    the expected verdict) is the PRIMARY metric; ``judge_mean`` is carried
    alongside as the SECONDARY signal so the demotion is visible in one table.
    ``n_scored`` counts only rows that were deterministically scored
    (``verdict_correct is not None``); an errored / no-target row is excluded
    from both the accuracy and the parse-fail denominators.
    """

    model: str
    n_scored: int
    n_correct: int
    accuracy: float
    n_parse_fail: int
    parse_fail_rate: float
    judge_mean: float


def _aggregate_verdicts_by_model(report: BenchmarkReport) -> list[_VerdictAggregate]:
    """Group rows by model and compute per-model verdict-accuracy aggregates.

    Iteration order matches ``report.models`` (operator CLI column order). Only
    deterministically-scored rows (``verdict_correct is not None``) feed the
    accuracy + parse-fail rates; ``judge_mean`` (the SECONDARY signal) is the
    mean over non-error rows, matching :func:`_aggregate_by_model`. Empty
    denominators yield ``0.0`` rates rather than dividing by zero.
    """
    by_model: dict[str, list[BenchmarkRow]] = {m: [] for m in report.models}
    for row in report.rows:
        by_model.setdefault(row.model, []).append(row)

    out: list[_VerdictAggregate] = []
    for model in report.models:
        rows = by_model.get(model, [])
        scored = [r for r in rows if r.verdict_correct is not None]
        n_scored = len(scored)
        n_correct = sum(1 for r in scored if r.verdict_correct)
        n_parse_fail = sum(1 for r in scored if r.parse_ok is False)
        accuracy = n_correct / n_scored if n_scored else 0.0
        parse_fail_rate = n_parse_fail / n_scored if n_scored else 0.0
        ok_rows = [r for r in rows if r.error is None]
        judge_mean = sum(r.judge_scores.mean for r in ok_rows) / len(ok_rows) if ok_rows else 0.0
        out.append(
            _VerdictAggregate(
                model=model,
                n_scored=n_scored,
                n_correct=n_correct,
                accuracy=accuracy,
                n_parse_fail=n_parse_fail,
                parse_fail_rate=parse_fail_rate,
                judge_mean=judge_mean,
            )
        )
    return out


def render(report: BenchmarkReport) -> str:
    """Render the benchmark report as markdown.

    Sections:

      1. Header table (role, suite, timestamp, model + judge sets).
      2. (verdict roles only) Verdict accuracy -- the PRIMARY per-model
         metric (deterministic accuracy + parse-fail rate), with the
         judge-rubric mean carried alongside as a demoted SECONDARY signal.
      3. Per-row matrix (one per (prompt, model)) with all judge scores
         broken out + the mean; for verdict roles the row also carries the
         expected / parsed verdict + verdict_correct + parse_ok columns.
      4. Per-model judge aggregate (mean judge score, total cost, mean
         latency, error count). For a verdict role this is the SECONDARY
         judge view; Section 2 is the metric that gates the decision.
    """
    verdict_report = _is_verdict_report(report)
    lines: list[str] = []
    lines.append(f"# Benchmark report: {report.role}")
    lines.append("")

    # ---- Section 1: header --------------------------------------------
    lines.append("## Header")
    lines.append("")
    lines.append("| field | value |")
    lines.append("| --- | --- |")
    lines.append(f"| role | {_escape_md_cell(report.role)} |")
    lines.append(f"| suite | {_escape_md_cell(report.suite_path)} |")
    lines.append(f"| timestamp | {_escape_md_cell(report.timestamp)} |")
    lines.append("| models | " + _escape_md_cell(", ".join(report.models)) + " |")
    lines.append("| judges | " + _escape_md_cell(", ".join(report.judges)) + " |")
    lines.append(f"| n_rows | {len(report.rows)} |")
    lines.append("")

    # ---- Section 2: verdict accuracy (PRIMARY, verdict roles only) -----
    # Deterministic accuracy is the metric that gates the decision (does the
    # PRODUCTION parse_verdict extract the expected verdict?); the judge mean
    # is a demoted secondary signal in the rightmost column. Placed before the
    # per-row matrix so the primary metric is the first number the operator
    # reads. Non-verdict roles (coder/retro/replay) skip this section entirely
    # -- their report is byte-identical to before.
    if verdict_report:
        lines.append("## Verdict accuracy (PRIMARY metric)")
        lines.append("")
        lines.append(
            "Deterministic accuracy: fraction of scored entries where the PRODUCTION "
            "parse_verdict extracted the expected_outcome. The judge-rubric mean "
            "(rightmost column) is a SECONDARY signal, not the primary metric."
        )
        lines.append("")
        lines.append(
            "| model | n_scored | accuracy | n_correct | parse_fail_rate | judge_mean (secondary) |"
        )
        lines.append("| --- | --- | --- | --- | --- | --- |")
        for vagg in _aggregate_verdicts_by_model(report):
            lines.append(
                "| "
                + _escape_md_cell(vagg.model)
                + f" | {vagg.n_scored}"
                + f" | {_fmt_float(vagg.accuracy, 2)}"
                + f" | {vagg.n_correct}"
                + f" | {_fmt_float(vagg.parse_fail_rate, 2)}"
                + f" | {_fmt_float(vagg.judge_mean, 2)} |"
            )
        lines.append("")

    # ---- Section 3: per-row matrix ------------------------------------
    lines.append("## Per-prompt rows")
    lines.append("")
    header = ["prompt_id", "model", "mean_score"]
    header.extend(report.judges)
    header.extend(["cost_usd", "latency_s", "error"])
    if verdict_report:
        header.extend(["expected", "parsed_verdict", "verdict_correct", "parse_ok"])
    lines.append("| " + " | ".join(header) + " |")
    lines.append("| " + " | ".join(["---"] * len(header)) + " |")
    for row in report.rows:
        # Build per-judge cells in the SAME order as report.judges so the
        # column lookup is stable even if judge_scores arrived in a
        # different order. Missing-judge cells render as "n/a" rather
        # than crashing -- defensive against a future change in score().
        per_judge_lookup = {js.judge: js.score for js in row.judge_scores.scores}
        per_judge_cells = [
            (_fmt_float(per_judge_lookup[j], 2) if j in per_judge_lookup else "n/a")
            for j in report.judges
        ]
        cells = [
            _escape_md_cell(row.prompt_id),
            _escape_md_cell(row.model),
            _fmt_float(row.judge_scores.mean, 2),
            *per_judge_cells,
            _fmt_float(row.cost_usd),
            _fmt_float(row.latency_s, 3),
            _escape_md_cell(row.error) if row.error else "",
        ]
        if verdict_report:
            cells.extend(
                [
                    _escape_md_cell(row.expected_outcome) if row.expected_outcome else "",
                    _escape_md_cell(row.parsed_verdict) if row.parsed_verdict else "",
                    _fmt_verdict_cell(row.verdict_correct),
                    _fmt_verdict_cell(row.parse_ok),
                ]
            )
        lines.append("| " + " | ".join(cells) + " |")
    lines.append("")

    # ---- Section 3: aggregate -----------------------------------------
    lines.append("## Per-model aggregate")
    lines.append("")
    lines.append("| model | n_prompts | mean_score | total_cost | mean_latency | n_errors |")
    lines.append("| --- | --- | --- | --- | --- | --- |")
    for agg in _aggregate_by_model(report):
        lines.append(
            "| "
            + _escape_md_cell(agg.model)
            + f" | {agg.n_prompts}"
            + f" | {_fmt_float(agg.mean_score, 2)}"
            + f" | {_fmt_float(agg.total_cost)}"
            + f" | {_fmt_float(agg.mean_latency, 3)}"
            + f" | {agg.n_errors} |"
        )
    lines.append("")
    return "\n".join(lines)


def _row_to_jsonable(row: BenchmarkRow) -> dict[str, object]:
    """Flatten one :class:`BenchmarkRow` into a JSON-friendly dict.

    ``judge_scores`` becomes a nested object so each row line is
    self-contained (Phase N's consumer reads line-by-line and does not
    join across rows). ``response`` is included verbatim; consumers
    that don't need it can drop the field on ingest. ``no_diff`` flags
    the coder.no_diff failure (a code-expected coder row that wrote zero
    files, force-scored 0) so Phase N can filter it without reparsing
    ``response``.

    The four verdict fields (Phase CV Step 8, G3) are emitted on EVERY row
    (``null`` for non-verdict roles + errored / no-target rows) so the JSONL
    schema is stable across roles. ``verdict_correct`` is the deterministic
    PRIMARY accuracy signal and ``parse_ok`` the per-row parse-failure flag
    (Step 9 will gate a run on a high parse-fail rate); both are computed via
    the PRODUCTION ``parse_verdict``, and the nested ``judge_scores`` is the
    demoted SECONDARY signal for verdict roles.
    """
    return {
        "prompt_id": row.prompt_id,
        "model": row.model,
        "response": row.response,
        "cost_usd": row.cost_usd,
        "latency_s": row.latency_s,
        "error": row.error,
        "no_diff": row.no_diff,
        "expected_outcome": row.expected_outcome,
        "parsed_verdict": row.parsed_verdict,
        "verdict_correct": row.verdict_correct,
        "parse_ok": row.parse_ok,
        "judge_scores": {
            "mean": row.judge_scores.mean,
            "scores": [
                {"judge": s.judge, "score": s.score, "rationale": s.rationale}
                for s in row.judge_scores.scores
            ],
        },
    }


def render_jsonl(report: BenchmarkReport) -> str:
    """Render the benchmark report as newline-delimited JSON.

    The first JSONL line is a ``{"kind": "header", ...}`` record
    carrying ``role``, ``suite_path``, ``timestamp``, ``models``,
    ``judges``, and ``n_rows``; subsequent lines are
    ``{"kind": "row", ...}`` records, one per :class:`BenchmarkRow`.
    Consumers filter on ``kind`` to separate the two so a single
    ``scores.jsonl`` file is fully self-describing.
    """
    lines: list[str] = []
    header = {
        "kind": "header",
        "role": report.role,
        "suite_path": report.suite_path,
        "models": list(report.models),
        "judges": list(report.judges),
        "timestamp": report.timestamp,
        "n_rows": len(report.rows),
    }
    lines.append(json.dumps(header, sort_keys=True))
    for row in report.rows:
        payload = {"kind": "row", **_row_to_jsonable(row)}
        lines.append(json.dumps(payload, sort_keys=True))
    return "\n".join(lines) + "\n"


__all__ = ["render", "render_jsonl"]
