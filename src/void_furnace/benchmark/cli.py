"""``void_furnace benchmark`` CLI (Phase M Step M7).

Wires the benchmark module into the top-level argparse tree via
:func:`register_subparsers`, mirroring the pattern used by
:mod:`void_furnace.harness.cli`.

Reads a YAML suite, dispatches :func:`void_furnace.benchmark.run`,
writes ``report.md`` + ``scores.jsonl`` to an output directory under
``harness/_tmp/benchmark-<timestamp>/`` by default. Prints a single
summary line on stdout (separate from the file outputs) so a calling
shell script can grep the line for at-a-glance results.

The CLI does NOT pass test stubs; production invocations always hit
real ModelClient adapters (which themselves dispatch to real LLMs).
Tests of the CLI itself pass an alternate factory via the
:func:`run_from_args` entry point's ``model_client_factory`` /
``judge_client_factory`` kwargs (see ``tests/test_benchmark/test_cli.py``).
"""

from __future__ import annotations

import argparse
import logging
import re
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

import yaml

from void_furnace import harness
from void_furnace.benchmark.report import render, render_jsonl
from void_furnace.benchmark.runner import (
    INVOKE_TIMEOUT_S,
    VALID_ROLES,
    VERDICT_ROLES,
    BenchmarkReport,
    EmptyPromptTemplateError,
    HarnessFallbackError,
    JudgeParseFailureError,
    run,
)
from void_furnace.harness.loader import FALLBACK_VERSION, harness_root
from void_furnace.models.protocol import ModelClient

logger = logging.getLogger(__name__)


def _split_csv(value: str) -> list[str]:
    """Parse a comma-separated CLI value.

    Strips whitespace around each entry and drops empty entries (so
    ``"a,,b"`` and ``"a,b"`` are equivalent). Empty input raises
    :class:`argparse.ArgumentTypeError`.
    """
    parts = [p.strip() for p in value.split(",")]
    parts = [p for p in parts if p]
    if not parts:
        raise argparse.ArgumentTypeError(f"expected comma-separated list, got {value!r}")
    return parts


def _load_suite(path: Path) -> list[dict[str, Any]]:
    """Read + parse a YAML suite file into a list of entry dicts.

    Accepts either:
      - A top-level YAML list of entries.
      - A top-level YAML mapping with an ``entries`` key holding the list.

    Validates that every entry has a non-empty ``id`` and a
    ``judge_rubric`` (the two fields the runner + judge module
    consume directly). Other fields (``prompt_substitutions``,
    ``expected_outcome``, ``source``) are passed through to the runner
    unmodified.
    """
    raw = path.read_text(encoding="utf-8")
    data = yaml.safe_load(raw)
    if data is None:
        raise ValueError(f"suite file {path} is empty")
    if isinstance(data, dict) and "entries" in data:
        entries_raw = data["entries"]
    else:
        entries_raw = data
    if not isinstance(entries_raw, list):
        raise ValueError(
            f"suite file {path} must be a YAML list (or a mapping with an 'entries' "
            f"list); got {type(entries_raw).__name__}"
        )
    entries: list[dict[str, Any]] = []
    for i, entry in enumerate(entries_raw):
        if not isinstance(entry, dict):
            raise ValueError(
                f"suite file {path} entry #{i} must be a mapping; got {type(entry).__name__}"
            )
        if not entry.get("id"):
            raise ValueError(f"suite file {path} entry #{i} is missing required 'id' field")
        if "judge_rubric" not in entry or not entry["judge_rubric"]:
            raise ValueError(
                f"suite file {path} entry #{i} (id={entry.get('id')!r}) is missing "
                f"required 'judge_rubric' field"
            )
        entries.append(entry)
    if not entries:
        raise ValueError(f"suite file {path} has zero entries")
    return entries


def _safe_filename(timestamp: str) -> str:
    """Convert an ISO8601 timestamp into a path-safe directory suffix.

    The runner's default ``now()`` produces strings like
    ``"2026-05-28T12:34:56.123456+00:00"`` which contain colons +
    plus signs that break paths on Windows. We collapse all
    non-alphanumeric chars to dashes so the operator's ``--output-dir
    auto`` flow works on every supported platform.
    """
    return re.sub(r"[^A-Za-z0-9]+", "-", timestamp).strip("-")


def _summary_line(report: BenchmarkReport, output_dir: Path) -> str:
    """One-line stdout summary suitable for ``grep`` in a calling shell.

    For a verdict role (triage + validator aliases) the PRIMARY metric is the
    deterministic verdict accuracy -- fraction of scored rows where the
    PRODUCTION parse_verdict matched the expected_outcome -- prepended as an
    ``accuracy X.XX (primary)`` clause; the judge mean is retained but labeled
    ``(judge, secondary)``. Non-verdict roles (coder/retro/replay) keep the
    judge mean as the headline number, byte-identical to before.
    """
    n_models = len(report.models)
    n_prompts = len({r.prompt_id for r in report.rows})
    n_calls = len(report.rows)
    ok_rows = [r for r in report.rows if r.error is None]
    if ok_rows:
        mean_score = sum(r.judge_scores.mean for r in ok_rows) / len(ok_rows)
    else:
        mean_score = 0.0
    total_cost = sum(r.cost_usd for r in report.rows)
    accuracy_clause = ""
    score_suffix = ""
    if report.role in VERDICT_ROLES:
        scored = [r for r in report.rows if r.verdict_correct is not None]
        accuracy = sum(1 for r in scored if r.verdict_correct) / len(scored) if scored else 0.0
        accuracy_clause = f"accuracy {accuracy:.2f} (primary), "
        score_suffix = " (judge, secondary)"
    return (
        f"benchmark complete: {n_prompts} prompts x {n_models} models = "
        f"{n_calls} calls, {accuracy_clause}mean score {mean_score:.2f}{score_suffix}, "
        f"total cost ${total_cost:.4f}, output at {output_dir}"
    )


def _resolve_output_dir(
    cli_value: str | None,
    report_timestamp: str,
) -> Path:
    """Pick the output dir: CLI override OR derive from report timestamp."""
    if cli_value:
        return Path(cli_value)
    safe = _safe_filename(report_timestamp)
    return harness_root() / "_tmp" / f"benchmark-{safe}"


def run_from_args(
    args: argparse.Namespace,
    *,
    model_client_factory: Callable[[str], ModelClient] | None = None,
    judge_client_factory: Callable[[str], ModelClient] | None = None,
    stdout: Any = None,
) -> int:
    """Run the benchmark + write outputs, returning a process exit code.

    Split out from :func:`cmd_benchmark` so tests can inject stub
    client factories without monkeypatching the production factory.
    The production entry point (:func:`cmd_benchmark`) does not pass
    factories and gets the real production behavior.

    ``stdout`` defaults to ``sys.stdout``; tests pass an ``io.StringIO``
    to capture the summary line.
    """
    if stdout is None:
        stdout = sys.stdout

    role: str = args.role
    # Defensive: argparse normally rejects via choices=, but direct
    # programmatic callers of run_from_args bypass that.
    if role not in VALID_ROLES:
        print(
            f"error: --role {role!r} not in valid roles: {VALID_ROLES}",
            file=sys.stderr,
        )
        return 2

    suite_path = Path(args.suite)
    if not suite_path.is_file():
        print(f"error: --suite {suite_path} does not exist", file=sys.stderr)
        return 2

    try:
        suite = _load_suite(suite_path)
    except (ValueError, yaml.YAMLError) as exc:
        print(f"error: failed to load suite {suite_path}: {exc}", file=sys.stderr)
        return 2

    # Fail loud on fallback config (measurement-validity rule "fail loud on
    # fallback config"). Checked ONCE here, before the sweep -- NOT per entry.
    # If harness resolution degraded to the R8 catastrophe fallback snapshot,
    # EVERY benchmarked prompt would run against the bundled fallback prompts
    # and the resulting numbers would be indistinguishable from a real run: a
    # silent instrument failure. Refuse to run rather than emit invalid
    # measurements. This is the exact class that poisoned Windows benchmark
    # runs (VF_REPO_ROOT unset -> compiled-in repo-root default doesn't exist
    # on this OS -> harness.current() silently serves fallback prompts). The
    # live factory's fallback path is untouched -- only this instrument aborts.
    snapshot = harness.current()
    if snapshot.version == FALLBACK_VERSION:
        print(
            "error: harness resolved to the R8 catastrophe FALLBACK snapshot "
            f"(version={FALLBACK_VERSION!r}); the benchmark REFUSES to run against "
            "fallback prompts because its numbers would be silently invalid. Likely "
            "cause: VF_REPO_ROOT is unset (or VF_HARNESS_DIR points nowhere), so the "
            "harness root path does not exist on this OS. Fix: set VF_REPO_ROOT to the "
            "repo root (the directory containing harness/CURRENT) and re-run. See "
            "dev/.claude/rules/measurement-validity.md 'fail loud on fallback config'.",
            file=sys.stderr,
        )
        return 2

    # Per-invocation timeout: default to INVOKE_TIMEOUT_S, but honor an
    # explicit --timeout-s override. Programmatic callers (tests) build a
    # Namespace without the attribute, so resolve via getattr with the
    # default rather than args.timeout_s directly.
    timeout_s = getattr(args, "timeout_s", INVOKE_TIMEOUT_S)

    try:
        report = run(
            role=role,
            models=args.models,
            judges=args.judges,
            suite=suite,
            model_client_factory=model_client_factory,
            judge_client_factory=judge_client_factory,
            suite_path=str(suite_path),
            timeout_s=timeout_s,
        )
    except (EmptyPromptTemplateError, HarnessFallbackError, JudgeParseFailureError) as exc:
        # EmptyPromptTemplateError: a role whose prompt is missing/blank in the
        # (real) active snapshot. HarnessFallbackError: run()'s own fallback
        # backstop -- in the normal cli path the pre-run fallback check above
        # fires FIRST (returns exit 2 before run() is called), so this arm only
        # trips if that pre-check is ever removed/reordered; catching it keeps a
        # clean exit-2 instead of a traceback. JudgeParseFailureError: the
        # post-sweep judge parse-fail-rate gate tripped (the judge model can't
        # emit the SCORE: format), so the emitted mean would be a silent lie.
        # All three messages are already actionable -- surface verbatim.
        print(f"error: {exc}", file=sys.stderr)
        return 2

    output_dir = _resolve_output_dir(args.output_dir, report.timestamp)
    output_dir.mkdir(parents=True, exist_ok=True)
    md_path = output_dir / "report.md"
    jsonl_path = output_dir / "scores.jsonl"
    md_path.write_text(render(report), encoding="utf-8")
    jsonl_path.write_text(render_jsonl(report), encoding="utf-8")

    print(_summary_line(report, output_dir), file=stdout)
    return 0


def cmd_benchmark(args: argparse.Namespace) -> int:
    """Argparse handler for ``void_furnace benchmark``.

    Production entry point -- always uses the real model + judge
    factories. Returns the process exit code.
    """
    return run_from_args(args)


def register_subparsers(parent: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    """Attach the ``benchmark`` subparser to ``parent``.

    Called from :func:`void_furnace.main.build_parser` next to the
    ``harness`` and ``iteration`` subparsers.
    """
    benchmark_p = parent.add_parser(
        "benchmark",
        help="Run a model x prompt benchmark sweep with N-judge averaging",
    )
    benchmark_p.add_argument(
        "--role",
        required=True,
        choices=list(VALID_ROLES),
        help="Role whose harness prompt is used as the template",
    )
    benchmark_p.add_argument(
        "--models",
        required=True,
        type=_split_csv,
        help=(
            "Comma-separated list of 'provider/model_id' pairs (e.g. "
            "'anthropic_cli/claude-sonnet-4-6,deepseek/deepseek-chat')"
        ),
    )
    benchmark_p.add_argument(
        "--judges",
        required=True,
        type=_split_csv,
        help=(
            "Comma-separated list of 'provider/model_id' pairs to use as "
            "LLM-as-judge graders. Same shape as --models."
        ),
    )
    benchmark_p.add_argument(
        "--suite",
        required=True,
        type=str,
        help="Path to the YAML suite file (see harness/benchmarks/<role>.yaml)",
    )
    benchmark_p.add_argument(
        "--output-dir",
        dest="output_dir",
        type=str,
        default=None,
        help=(
            "Where to write report.md + scores.jsonl. Defaults to "
            "harness/_tmp/benchmark-<timestamp>/. Existing files in "
            "this directory are overwritten."
        ),
    )
    benchmark_p.add_argument(
        "--timeout-s",
        dest="timeout_s",
        type=int,
        default=INVOKE_TIMEOUT_S,
        help=(
            "Per-invocation timeout in seconds for each model + judge call "
            f"(default {INVOKE_TIMEOUT_S}). Raise it for LOCAL agentic coders "
            "whose first turn pays a cold model-swap + large-prompt prefill "
            "(e.g. a llama.cpp llama-swap front, where the default 180s is too "
            "short and a real build force-scores 0 as a spurious no_diff)."
        ),
    )
    benchmark_p.set_defaults(func=cmd_benchmark)


__all__ = [
    "cmd_benchmark",
    "register_subparsers",
    "run_from_args",
]
