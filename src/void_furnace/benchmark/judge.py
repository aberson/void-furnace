"""Judge harness (Phase M Step M7).

Per D8 (critic-LLM-as-judge, provider-agnostic): the same prompt
template is sent to every judge model regardless of provider. The
prompt asks the judge to emit ``SCORE: N`` followed by ``RATIONALE: ...``
in a fixed shape so this module can parse it back deterministically.

Each judge is sampled ``k`` times (default :data:`JUDGE_SAMPLE_K` = 3)
and its :class:`JudgeScore` is the MEDIAN of the successfully-parsed
samples -- a single-sample judge scored the same build 10 and 5 (noise),
so k>=3 + median is the measurement-validity remedy (dev/.claude/rules/
measurement-validity.md, "Calibrate with anchors ... k>=3 samples or a
median").

On parse failure, the sample is discarded from the median AND counted
toward the sweep's judge parse-failure rate (:attr:`JudgeScores.parse_fail_samples`
/ :attr:`JudgeScores.parse_total_samples`) that :func:`void_furnace.benchmark.runner.run`
gates on (a parse-fail rate that silently drags means toward zero is a
silent instrument failure). When ALL ``k`` samples for a judge parse-fail
the judge contributes a ``0.0`` with a ``"parse-error: <truncated response>"``
rationale (as before) AND those failures count toward the rate -- the
per-judge breakdown stays visible to the operator and the mean is still
well-defined.

KDD-2 holdout: this module is benchmarking infrastructure; it never
runs as part of the validator critic path. The shared substring
``"critic"`` in the docstring is intentional (LLM-as-judge IS a form of
critic prompting) but does NOT implicate the holdout invariant.

KDD-13 subprocess discipline: this module does not spawn subprocesses
directly -- it invokes adapters that already enforce ``shell=False``.
"""

from __future__ import annotations

import logging
import re
import statistics
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Final

from void_furnace.models.factory import get_client
from void_furnace.models.protocol import ModelClient, RoleAssignment

logger = logging.getLogger(__name__)

# Default per-judge timeout. Generous enough for a 4-sentence judge
# response from any provider; tight enough that a stuck judge does not
# block a 100-prompt sweep indefinitely.
JUDGE_TIMEOUT_S: Final[int] = 120

# Default number of times each judge is sampled per (prompt, response) cell.
# The judge's contribution is the MEDIAN of the parsed samples. k>=3 (an odd
# default so the median is a real middle sample, not an average of two) tames
# the single-sample judge noise the measurement-validity rule warns about (the
# same build scored 10 then 5). Kept a module constant so tests + a future CLI
# flag reference ONE source of truth.
JUDGE_SAMPLE_K: Final[int] = 3

# Score regex. Tolerates leading whitespace + missing newline so a judge
# that emits ``SCORE: 7.5\nRATIONALE: ...`` or ``  SCORE:7`` both parse.
# Case-sensitive on the "SCORE:" anchor (the prompt template asks for
# uppercase) to avoid matching the rubric's own use of the word.
_SCORE_RE: Final[re.Pattern[str]] = re.compile(
    r"SCORE\s*:\s*(-?\d+(?:\.\d+)?)",
)

# Rationale regex. Captures everything after ``RATIONALE:`` up to the
# next blank line OR end-of-string -- judges occasionally tack on extra
# prose after the rationale; we surface only the rationale itself in
# the report.
_RATIONALE_RE: Final[re.Pattern[str]] = re.compile(
    r"RATIONALE\s*:\s*(.+?)(?:\n\s*\n|$)",
    re.DOTALL,
)


@dataclass(frozen=True, slots=True)
class JudgeScore:
    """One judge's verdict on one (prompt, response) pair.

    ``judge`` is the ``provider/model_id`` string (e.g.
    ``"anthropic_cli/claude-sonnet-4-6"``) -- the same shape consumed
    by :func:`_parse_model_spec`. ``score`` is in the 0..10 range per
    the rubric (clamped to 0.0 on parse failure). ``rationale`` is the
    judge's 1-2 sentence explanation; for parse-failure cases it begins
    with ``"parse-error:"`` so a downstream consumer can filter or
    surface to the operator.
    """

    judge: str
    score: float
    rationale: str


@dataclass(frozen=True, slots=True)
class JudgeScores:
    """Aggregate of N judge verdicts on one (prompt, response) pair.

    ``mean`` is computed in :meth:`__post_init__` from ``scores`` so a
    construction-time caller cannot mis-state the mean. Empty ``scores``
    yields ``mean = 0.0`` -- the only call site that hits this branch
    is the runner's error-path (model invocation failed → no judging
    attempted), and the row's ``error`` field tells the operator that
    the 0.0 is not a real judgment.

    ``parse_fail_samples`` / ``parse_total_samples`` expose the JUDGE
    parse-failure signal for this cell (POOLED across every judge) so
    :func:`void_furnace.benchmark.runner.run` can aggregate it across the whole
    sweep. ``parse_total_samples`` counts only samples that RETURNED a response
    to parse (parsed-ok + parse-failed); invoke-errored samples (a raised
    adapter exception) are a distinct failure mode and are excluded from both,
    so the rate measures parseability alone.

    ``per_judge_parse_stats`` carries the SAME signal broken out PER JUDGE --
    a tuple of ``(judge_spec, n_parse_fail, n_parse_attempts)`` triples, one per
    judge in this cell. The runner accumulates these across cells and gates on
    EACH judge's own rate, so ONE fully-broken judge in a multi-judge sweep can
    no longer be diluted below the threshold by its healthy peers (a broken
    judge force-scores 0.0 into every mean -- the exact silent instrument
    failure the measurement-validity rule forbids -- and the pooled counters
    would let a 2-judge / 1-broken sweep sit at exactly 0.50 and slip the gate).
    A single-judge sweep's per-judge rate EQUALS the pooled rate, so single-judge
    behavior (e.g. the promotion gate) is unchanged.

    All three parse fields default to empty/0 so every direct
    ``JudgeScores(scores=...)`` construction (report/compare fixtures, the empty
    error-path sentinel) is unaffected, and none is serialized to the JSONL
    (consumers read only ``.mean`` / ``.scores``).
    """

    scores: tuple[JudgeScore, ...] = field(default_factory=tuple)
    mean: float = 0.0
    parse_fail_samples: int = 0
    parse_total_samples: int = 0
    per_judge_parse_stats: tuple[tuple[str, int, int], ...] = field(default_factory=tuple)

    def __post_init__(self) -> None:
        # frozen=True forbids attribute rebinding; use object.__setattr__
        # to install the computed mean. The constructor accepts ``mean``
        # as a positional kwarg only so a caller deserializing from JSON
        # can round-trip without recomputation, but the post-init recomputes
        # to keep producer/consumer drift from creeping in.
        if not self.scores:
            object.__setattr__(self, "mean", 0.0)
            return
        total = sum(s.score for s in self.scores)
        object.__setattr__(self, "mean", total / len(self.scores))


def build_judge_prompt(
    role: str,
    prompt: str,
    response: str,
    judge_rubric: str,
) -> str:
    """Construct the judge prompt sent to every judge model.

    Per D8 the prompt is identical across judges (no per-judge tuning).
    ``role`` is interpolated only into the framing sentence ("Given
    this <role> prompt and response") so the judge knows what kind of
    work it is scoring; it does NOT change the rubric or the scoring
    contract.
    """
    return (
        f"Given this {role} prompt and response, score on a 0-10 scale per the "
        f"rubric below and explain in 2 sentences.\n\n"
        f"RUBRIC:\n{judge_rubric}\n\n"
        f"PROMPT:\n{prompt}\n\n"
        f"RESPONSE:\n{response}\n\n"
        f"Reply with EXACTLY this two-line format and nothing else:\n"
        f"SCORE: <number>\n"
        f"RATIONALE: <two sentences explaining the score>\n"
    )


def parse_judge_response(text: str) -> tuple[float, str] | None:
    """Extract (score, rationale) from a judge's reply.

    Returns ``None`` if the score line is missing or unparseable. The
    rationale is best-effort: a missing ``RATIONALE:`` line yields the
    empty string but does NOT count as parse failure (the score is the
    load-bearing field).
    """
    score_match = _SCORE_RE.search(text)
    if score_match is None:
        return None
    try:
        score_val = float(score_match.group(1))
    except ValueError:
        return None
    # Clamp to the rubric's stated range. Models occasionally drift past
    # 10 ("11/10!"); we floor the silliness at the boundary so the mean
    # remains comparable across runs.
    if score_val < 0.0:
        score_val = 0.0
    if score_val > 10.0:
        score_val = 10.0
    rationale_match = _RATIONALE_RE.search(text)
    rationale = rationale_match.group(1).strip() if rationale_match else ""
    return score_val, rationale


def _truncate(text: str, limit: int = 200) -> str:
    """Truncate ``text`` to ``limit`` chars with an ellipsis marker."""
    flat = text.replace("\n", " ").strip()
    if len(flat) <= limit:
        return flat
    return flat[:limit] + "..."


def _default_judge_client_factory(spec: str) -> ModelClient:
    """Default judge-client factory: resolve via the global factory.

    Production callers omit ``judge_client_factory`` in :func:`score`
    and end up here, which dispatches to
    :func:`void_furnace.models.factory.get_client` with a fresh
    :class:`RoleAssignment`. Tests pass a stub factory.
    """
    provider, model_id = _parse_model_spec(spec)
    assignment = RoleAssignment(provider=provider, model_id=model_id)
    return get_client(assignment)


def _parse_model_spec(spec: str) -> tuple[str, str]:
    """Split ``"provider/model_id"`` into a (provider, model_id) tuple.

    ``model_id`` may itself contain slashes (e.g.
    ``"meta-llama/llama-4-scout"``); the first slash is the delimiter
    and everything after is the ``model_id``.
    """
    if "/" not in spec:
        raise ValueError(
            f"model spec {spec!r} must be 'provider/model_id' "
            f"(e.g. 'anthropic_cli/claude-sonnet-4-6')"
        )
    provider, _, model_id = spec.partition("/")
    if not provider or not model_id:
        raise ValueError(
            f"model spec {spec!r} must be 'provider/model_id' "
            f"(e.g. 'anthropic_cli/claude-sonnet-4-6')"
        )
    return provider, model_id


def score(
    prompt: str,
    response: str,
    judges: list[str],
    judge_rubric: str,
    *,
    role: str = "role",
    judge_client_factory: Callable[[str], ModelClient] | None = None,
    cwd: Path | None = None,
    timeout_s: int = JUDGE_TIMEOUT_S,
    k: int = JUDGE_SAMPLE_K,
) -> JudgeScores:
    """Score one (prompt, response) pair across ``judges`` with k-sample medians.

    Each judge in ``judges`` is sampled ``k`` times (default
    :data:`JUDGE_SAMPLE_K` = 3) with the prompt produced by
    :func:`build_judge_prompt`, and its :class:`JudgeScore` is the MEDIAN of
    the successfully-PARSED samples (:func:`statistics.median` -- for an even
    number of surviving samples it AVERAGES the two middle values, chosen over
    ``median_low`` so both middle judgments count; with the odd default ``k``
    the median is a real middle sample). Median over k>=3 tames the
    single-sample judge noise the measurement-validity rule warns about.

    A stub in tests can vary its response across the ``k`` samples because the
    factory + client are called PER SAMPLE (never a single hardcoded call), so
    the median path is exercisable deterministically.

    Failure handling, per sample:

    - PARSE-FAIL (the judge returned a response but no ``SCORE:`` line): the
      sample is dropped from the median and counted toward
      ``parse_total_samples`` + ``parse_fail_samples`` -- a parse-fail is a real
      signal, not silently discarded. If SOME of a judge's k samples parse-fail
      the median is taken over the survivors; if ALL k parse-fail the judge
      contributes a ``0.0`` with a ``"parse-error:"`` rationale (as before) and
      counts as a fully-failed judge for the sweep's parse-fail rate.
    - INVOKE-ERROR (a raised adapter exception -- HTTP error, timeout): kept
      DISTINCT from parse-error as before; the sample is excluded from BOTH
      parse counters (a broken transport is not a broken output format). If a
      judge's every sample invoke-errors AND none parse-failed, it contributes a
      ``0.0`` with an ``"invoke-error:"`` rationale.

    Judging stays best-effort by design; the run continues past a failed judge.
    """
    if judge_client_factory is None:
        judge_client_factory = _default_judge_client_factory
    if cwd is None:
        cwd = Path.cwd()
    if k < 1:
        raise ValueError(f"k must be >= 1, got {k}")

    judge_results: list[JudgeScore] = []
    sweep_parse_fail = 0
    sweep_parse_total = 0
    per_judge_parse_stats: list[tuple[str, int, int]] = []
    for spec in judges:
        provider, model_id = _parse_model_spec(spec)
        assignment = RoleAssignment(provider=provider, model_id=model_id)
        judge_prompt = build_judge_prompt(role, prompt, response, judge_rubric)

        parsed_samples: list[float] = []
        last_rationale = ""
        n_parse_fail = 0
        last_parse_fail_text = ""
        last_invoke_error = ""
        for _sample in range(k):
            try:
                client = judge_client_factory(spec)
                result = client.invoke(
                    role=f"benchmark_judge_{provider}",
                    prompt=judge_prompt,
                    assignment=assignment,
                    cwd=cwd,
                    timeout_s=timeout_s,
                )
            except Exception as exc:  # noqa: BLE001
                # Judge invocation failed (HTTP error, timeout, etc.). A raised
                # exception is an invoke-error -- distinct from a parse failure
                # and excluded from the parse-fail rate (transport != format).
                last_invoke_error = _truncate(str(exc))
                logger.warning(
                    "benchmark.judge.invoke_failed",
                    extra={"judge": spec, "error": str(exc), "sample": _sample},
                )
                continue

            parsed = parse_judge_response(result.stdout)
            if parsed is None:
                n_parse_fail += 1
                last_parse_fail_text = _truncate(result.stdout)
                continue
            score_val, rationale = parsed
            parsed_samples.append(score_val)
            last_rationale = rationale

        # A parse-attempt is a sample that returned a response to parse
        # (parsed-ok + parse-failed); invoke-errored samples are excluded.
        n_parse_attempts = n_parse_fail + len(parsed_samples)
        sweep_parse_fail += n_parse_fail
        sweep_parse_total += n_parse_attempts
        per_judge_parse_stats.append((spec, n_parse_fail, n_parse_attempts))

        if parsed_samples:
            median_score = statistics.median(parsed_samples)
            note = f" [median of {len(parsed_samples)}/{k} judge samples]"
            judge_results.append(
                JudgeScore(judge=spec, score=median_score, rationale=last_rationale + note)
            )
        elif n_parse_fail > 0:
            # Every returned sample was unparseable -> a fully-failed judge.
            judge_results.append(
                JudgeScore(
                    judge=spec,
                    score=0.0,
                    rationale=f"parse-error: {last_parse_fail_text}",
                )
            )
        else:
            # Every sample invoke-errored (no response ever returned).
            judge_results.append(
                JudgeScore(
                    judge=spec,
                    score=0.0,
                    rationale=f"invoke-error: {last_invoke_error}",
                )
            )

    return JudgeScores(
        scores=tuple(judge_results),
        parse_fail_samples=sweep_parse_fail,
        parse_total_samples=sweep_parse_total,
        per_judge_parse_stats=tuple(per_judge_parse_stats),
    )


__all__ = [
    "JUDGE_SAMPLE_K",
    "JUDGE_TIMEOUT_S",
    "JudgeScore",
    "JudgeScores",
    "build_judge_prompt",
    "parse_judge_response",
    "score",
]
