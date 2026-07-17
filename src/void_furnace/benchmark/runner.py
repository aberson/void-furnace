"""Benchmark runner (Phase M Step M7).

Given a role + a list of models + a list of judges + a suite of prompts:
invokes every (model x prompt) combination, scores each response via
N-judge averaging (delegated to :mod:`void_furnace.benchmark.judge`),
captures cost + latency per call, and returns a frozen
:class:`BenchmarkReport`.

Determinism: ``model_client_factory`` and ``judge_client_factory`` are
dependency-injection seams used by tests; production callers omit them
and get the real factory. ``now`` defaults to a UTC ISO8601 string but
can be replaced with a frozen-time fake for golden-file tests.

Prompt assembly (Phase CV Step 7, G1 -- measurement validity): each
suite entry's ``prompt_substitutions`` fields are fed to the SAME
production prompt builder the live factory uses for that role
(:func:`workflows.triage.build_prompt`,
:func:`workflows.coder.build_prompt`,
:func:`holdout.build_critic_prompt`, :func:`workflows.retro.build_prompt`,
:func:`replay.build_prompt_from_template`), so the benchmarked prompt is
byte-identical to what the factory actually sends. The prior
double-brace substitution path never landed on production single-brace
prompts (production prompts use single-brace slots only) and appended a
raw payload block, so every role suite measured a NON-PRODUCTION prompt
shape -- a sibling system, not the one shipping (dev/.claude/rules/
measurement-validity.md, "Assemble through the production code path").
See :func:`_build_prompt` for the per-role builder dispatch.

KDD-2 holdout: the benchmark runner is benchmarking infrastructure;
it does NOT run as part of the production validator critic path. The
holdout invariant is unaffected.

KDD-13 subprocess discipline: this module does not spawn subprocesses
directly -- it invokes adapters that already enforce ``shell=False``.
"""

from __future__ import annotations

import logging
import re
import shutil
import tempfile
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Final

from void_furnace import harness as harness_module
from void_furnace import holdout, replay
from void_furnace.benchmark.judge import JudgeScores, score
from void_furnace.cost import synth_usd_signal
from void_furnace.iterations import IterationAggregates
from void_furnace.models.factory import get_client
from void_furnace.models.protocol import ModelClient, RoleAssignment
from void_furnace.workflows import coder, retro, triage, validator

logger = logging.getLogger(__name__)

# Default per-invocation timeout. Generous enough for most role prompts;
# tests pass their own stub clients so the timeout is moot for them.
INVOKE_TIMEOUT_S: Final[int] = 180

# Coder benchmark diff-scoring bounds. The agentic coder writes files into
# an isolated sandbox ``cwd``; the contents of that tree ARE the produced
# diff. We assemble a single text representation of it to feed the judge.
# Bound it so a runaway write doesn't blow the judge prompt: cap each file
# and the whole assembled diff, marking truncation so the judge (and a
# human reading the report) sees that the artifact was clipped.
DIFF_PER_FILE_CAP_BYTES: Final[int] = 64 * 1024
DIFF_TOTAL_CAP_BYTES: Final[int] = 200 * 1024

# Response-field marker recorded for a code-expected coder entry that wrote
# zero files. The row is force-scored 0 (no judge call) so the no_diff
# failure is unambiguous, not judge-dependent; the marker tells a human
# reading the report WHY the row scored 0. See coder.md Lever 4.
NO_DIFF_MARKER: Final[str] = "[no_diff: coder wrote zero files]"

# Valid role names. Mirrors the role set in models.toml schemas (M0+M4)
# so a typo in ``--role`` fails fast at the CLI rather than producing
# an empty report.
VALID_ROLES: Final[tuple[str, ...]] = (
    "triage",
    "coder",
    "validator",
    "validator_primary",
    "validator_adversarial",
    "retro",
    "replay",
)

# Roles that have a prompt file shipped under ``harness/<version>/prompts/``.
# A role outside this set (e.g. ``validator_primary``) reuses the
# ``critic`` prompt -- see :func:`_resolve_prompt_template`.
PROMPT_ROLE_MAP: Final[dict[str, str]] = {
    "triage": "triage",
    "coder": "coder",
    "validator": "critic",
    "validator_primary": "critic",
    "validator_adversarial": "critic",
    "retro": "retro",
    "replay": "critic",
}

# Roles whose production job IS to emit a parseable verdict AND whose suite
# ``expected_outcome`` vocab matches that verdict shape. For these the PRIMARY
# metric is deterministic ACCURACY -- does the PRODUCTION ``parse_verdict``
# extract the expected verdict from the transcript? -- not the LLM-judge's
# opinion of the transcript prose. The judge score is kept as a SECONDARY
# signal. Per the workspace measurement-validity rule ("Score the production
# artifact, not a proxy"): the metric's unit must match the decision's unit,
# and for a verdict role the decision's unit is "did the model emit the CORRECT
# verdict". ``coder`` stays diff-scored; ``retro`` / ``replay`` stay
# rubric-scored (their ``expected_outcome`` vocab -- CORRECT_DIAGNOSIS /
# GOVERNANCE_PR_PROPOSED / NO_ACTION / NO_FAILURE -- has no production
# ``parse_verdict``, so they cannot be deterministically scored).
VERDICT_ROLES: Final[tuple[str, ...]] = (
    "triage",
    "validator",
    "validator_primary",
    "validator_adversarial",
)

# Verbatim parse-failure sentinel reasons emitted by the production parsers
# (``triage.parse_verdict`` / ``validator.parse_verdict``) when no usable
# ``VERDICT:`` line is found. A parsed verdict carrying this exact reason means
# the model failed to emit a usable decision -- ``parse_ok`` is False and the
# reject-biased fallback verdict (NEEDS_CLARIFICATION / NEEDS_FIX) is NOT a real
# judgment. Keyed off ``.reason`` (not the fallback verdict) so a genuine
# NEEDS_CLARIFICATION / NEEDS_FIX verdict still counts as parse_ok=True. Mirrors
# the proven ``scripts/open_model_config_spike/replay.py`` pattern.
_TRIAGE_PARSE_FAIL_REASON: Final[str] = "could not parse triage output"
_VALIDATOR_PARSE_FAIL_REASON: Final[str] = "could not parse validator output"

# Judge parse-failure-rate abort threshold (Phase CV Step 9, G4). If MORE than
# this fraction of judge SAMPLES that returned a response failed to parse a
# ``SCORE:`` line across the whole sweep, the run ABORTS instead of emitting a
# low-but-real-looking mean. Rationale: a healthy judge parses ~100% of its
# outputs; occasional format drift is a few percent. A judge model that
# fundamentally cannot emit the ``SCORE: N`` shape parse-fails ~100%, and every
# such fail is silently force-scored 0.0 -- dragging the mean toward zero while
# looking like a real (bad) score. 0.5 cleanly separates "broken judge" (majority
# unparseable) from "healthy judge with the odd drift", per the measurement-validity
# rule ("a parse-fail-rate that silently drags means toward zero is a silent
# instrument failure ... a threshold that catches a broken judge"). The unit is
# per-SAMPLE across all judges x prompts x k (the finest grain -- it detects the
# broken-format judge directly), and invoke-errored samples are excluded from the
# denominator (a broken transport is not a broken output format).
JUDGE_PARSE_FAIL_RATE_THRESHOLD: Final[float] = 0.5


class EmptyPromptTemplateError(ValueError):
    """Raised when a role's resolved harness prompt template is empty.

    An empty template means the role's prompt is missing from the active
    harness snapshot (``KeyError`` from :meth:`HarnessSnapshot.prompt`) or the
    on-disk prompt file is blank -- so every benchmarked prompt would reach the
    model malformed and the run's numbers would be silently invalid. Per the
    workspace measurement-validity rule ("fail loud on fallback config"), the
    benchmark ABORTS rather than sweeping on with a blank template.

    Subclasses :class:`ValueError` so a caller with a generic ``except
    ValueError`` still catches it; :mod:`void_furnace.benchmark.cli` catches it
    specifically to surface an actionable exit-2 message naming the role.
    """


class JudgeParseFailureError(RuntimeError):
    """Raised when a benchmark sweep's JUDGE parse-failure rate exceeds
    :data:`JUDGE_PARSE_FAIL_RATE_THRESHOLD`.

    A judge whose model cannot emit the ``SCORE: N`` format parse-fails, and
    each parse-fail is force-scored ``0.0`` -- a low-but-real-looking mean that
    is indistinguishable from a judge that scored the work poorly. Per the
    workspace measurement-validity rule ("a parse-fail-rate that silently drags
    means toward zero is a silent instrument failure"), the run ABORTS LOUD
    rather than returning that poisoned mean, so a broken judge cannot quietly
    tank a candidate.

    Sibling to :class:`HarnessFallbackError` / :class:`EmptyPromptTemplateError`
    (the other fail-loud measurement guards). ``RuntimeError`` (not
    ``ValueError``) so it is distinct from the input-validation raises;
    :mod:`void_furnace.benchmark.cli` catches it as a clean exit-2 with an
    actionable message naming the rate + threshold.
    """


class HarnessFallbackError(RuntimeError):
    """Raised when :func:`run` is asked to benchmark the R8 catastrophe fallback.

    A backstop for direct callers of :func:`run` that bypass
    :func:`void_furnace.benchmark.cli.run_from_args` (e.g. the autoresearch
    version-promotion gate in
    :mod:`void_furnace.autoresearch.promotion_gate`). If harness resolution
    degraded to the R8 fallback snapshot (``version == FALLBACK_VERSION``),
    EVERY benchmarked prompt would run against the bundled fallback prompts and
    the resulting numbers would be indistinguishable from a real run -- a silent
    instrument failure that would poison a promote-vs-parent comparison.

    Per the workspace measurement-validity rule ("fail loud on fallback
    config"): an eval MUST abort -- not warn -- when its config resolution fell
    back. The live factory's fallback safety net is untouched; only this
    measurement instrument refuses to run. ``RuntimeError`` (not ``ValueError``)
    so it is distinct from the input-validation raises + the empty-template
    abort; :mod:`void_furnace.benchmark.cli` also catches it as a clean exit-2
    backstop should the pre-run cli check ever be removed or reordered.
    """


@dataclass(frozen=True, slots=True)
class BenchmarkRow:
    """One cell of the (model x prompt) benchmark matrix.

    ``cost_usd`` is the synthetic usd_signal for the model invocation
    only (judge cost is recorded separately, but Phase M Step M7 does
    NOT roll judge cost into ``cost_usd`` -- that field is the answer
    to "what did it cost to ask this model this prompt", which is what
    autoresearch (Phase N) needs for cost/quality tradeoff curves).

    ``latency_s`` is wall-clock from just-before invoke() to
    just-after, measured via ``time.perf_counter()``.

    ``error`` is ``None`` on success; on invocation failure it carries
    the truncated exception string and ``judge_scores`` is an empty
    :class:`JudgeScores` (mean 0.0, scores empty).

    ``no_diff`` is ``True`` only for the coder role when a code-expected
    entry (``expected_outcome`` != BLOCKED) wrote ZERO files into its
    sandbox -- the production ``coder.no_diff`` failure (coder.md Lever 4)
    that transcript-scoring is blind to. Such rows are force-scored 0
    WITHOUT calling the judge, and ``response`` carries
    :data:`NO_DIFF_MARKER`. It defaults to ``False`` so every non-coder
    row and every coder row that wrote files is unaffected, and so
    report.py / cli.py (which never read this field) stay compatible.

    The four verdict fields (Phase CV Step 8, G3) carry the DETERMINISTIC
    accuracy signal for the verdict roles (:data:`VERDICT_ROLES` -- triage +
    the validator aliases), whose production job is to emit a parseable
    verdict. They are populated ONLY for a verdict-role row that both
    succeeded (``error is None``) and carries a non-empty suite
    ``expected_outcome``; for every other row (coder / retro / replay, an
    errored verdict row, or a verdict entry with no ``expected_outcome``) all
    four stay ``None`` so those rows + existing consumers are byte-compatible:

    - ``expected_outcome`` -- the entry's expected verdict (the accuracy target).
    - ``parsed_verdict`` -- the verdict the PRODUCTION ``parse_verdict``
      extracted from the transcript (triage ``.decision`` / validator
      ``.outcome``); on parse failure this is the parser's reject-biased
      fallback (NEEDS_CLARIFICATION / NEEDS_FIX).
    - ``parse_ok`` -- ``False`` when the parser hit its parse-failure sentinel
      (no usable ``VERDICT:`` line), else ``True``. Exposed per-row so Step 9
      can gate a run on a high parse-fail rate.
    - ``verdict_correct`` -- the PRIMARY metric: ``True`` iff ``parse_ok`` AND
      ``parsed_verdict`` equals ``expected_outcome``. A parse failure is
      ``verdict_correct=False`` -- an unparseable verdict is a wrong verdict.
      ``judge_scores`` is still computed for these rows but is a SECONDARY
      signal, no longer the primary metric.
    """

    prompt_id: str
    model: str
    response: str
    cost_usd: float
    latency_s: float
    judge_scores: JudgeScores
    error: str | None = None
    no_diff: bool = False
    expected_outcome: str | None = None
    parsed_verdict: str | None = None
    verdict_correct: bool | None = None
    parse_ok: bool | None = None


@dataclass(frozen=True, slots=True)
class BenchmarkReport:
    """One full benchmark sweep.

    ``rows`` is a flat tuple of (n_prompts * n_models) cells. Per-model
    aggregates are computed by :func:`void_furnace.benchmark.report.render`
    from this tuple; the report dataclass itself stays close to the
    raw data so JSONL serialization (Phase N's consumer surface) is
    a flat row-per-line stream.
    """

    role: str
    suite_path: str
    models: tuple[str, ...]
    judges: tuple[str, ...]
    rows: tuple[BenchmarkRow, ...]
    timestamp: str


def _default_now() -> str:
    """Default timestamp source: UTC ISO8601 with the Z-style suffix
    that :mod:`void_furnace.run_dir` uses elsewhere.
    """
    return datetime.now(UTC).isoformat()


def _default_model_client_factory(spec: str) -> ModelClient:
    """Default model-client factory: resolve via the global factory."""
    provider, model_id = _parse_model_spec(spec)
    assignment = RoleAssignment(provider=provider, model_id=model_id)
    return get_client(assignment)


def _parse_model_spec(spec: str) -> tuple[str, str]:
    """Split ``"provider/model_id"`` into a (provider, model_id) tuple.

    Mirrors :func:`void_furnace.benchmark.judge._parse_model_spec`; the
    two are kept independent so judge.py can be exercised without
    importing the runner.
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


def _resolve_prompt_template(role: str) -> str:
    """Read the active harness's prompt for ``role``.

    Fails loud when ``role`` resolves to an empty prompt template -- either
    because the role has no prompt under the current harness (``KeyError`` from
    :meth:`HarnessSnapshot.prompt`, e.g. a role never shipped in a
    ``harness/<v>/prompts/`` directory) or the on-disk prompt file is blank. An
    empty template would send every benchmarked prompt to the model malformed,
    so per the workspace measurement-validity rule ("fail loud on fallback
    config") we raise :class:`EmptyPromptTemplateError` naming the role rather
    than returning ``""`` and silently invalidating the whole run.

    A NORMAL run (the role's prompt present + non-empty in the active snapshot)
    is unaffected: the loaded template is returned verbatim.
    """
    prompt_role = PROMPT_ROLE_MAP.get(role, role)
    snapshot = harness_module.current()
    try:
        template = snapshot.prompt(prompt_role)
    except KeyError as exc:
        raise EmptyPromptTemplateError(
            f"benchmark role {role!r} (prompt role {prompt_role!r}) has NO prompt in "
            f"harness snapshot version {snapshot.version!r}; refusing to run against a "
            f"missing template -- every benchmarked prompt would be malformed. "
            f"Fix: check the harness prompts (harness/<version>/prompts/{prompt_role}.md)."
        ) from exc
    if not template.strip():
        raise EmptyPromptTemplateError(
            f"benchmark role {role!r} (prompt role {prompt_role!r}) resolved to an EMPTY "
            f"prompt template in harness snapshot version {snapshot.version!r}; refusing to "
            f"run -- every benchmarked prompt would be malformed. "
            f"Fix: check the harness prompt file harness/<version>/prompts/{prompt_role}.md "
            f"is non-empty."
        )
    return template


def _sub(subs: Mapping[str, Any], key: str) -> str:
    """Return ``subs[key]`` as a string, defaulting to ``""``.

    The frozen suites carry every builder input as a string scalar, so a
    missing/None/non-string field normalizes to the empty string the
    production builders tolerate -- e.g. a suite entry with no
    ``claude_md`` renders the coder's governance section empty, exactly
    as production's ``coder._read_or_placeholder`` degrades a missing
    governance file. This never fabricates content, so the benchmarked
    prompt stays byte-identical to the production prompt over the same
    inputs.
    """
    val = subs.get(key)
    return val if isinstance(val, str) else ""


_ISSUE_NUM_RE: Final = re.compile(r"#(\d+)")


def _entry_issue_number(entry: Mapping[str, Any]) -> int:
    """Source the coder ``issue_number`` from the entry's attribution.

    ``coder.build_prompt`` substitutes ``{issue_number}`` into the coder
    template (harness coder.md line 42), so the value materially affects
    the rendered prompt. We take the FIRST ``#<n>`` in ``source`` (else
    ``id``) -- e.g. ``void_furnace_calc#20 (closed via PR #41)`` -> 20,
    the issue, not the PR. Synthetic entries carry no ``#<n>`` and fall
    back to ``0`` (a placeholder int; the frozen synthetic entries score
    a refusal/no_diff shape where the number is immaterial).
    """
    for field in ("source", "id"):
        val = entry.get(field)
        if isinstance(val, str):
            match = _ISSUE_NUM_RE.search(val)
            if match is not None:
                return int(match.group(1))
    return 0


def _as_gates(value: Any) -> list[str]:
    """Coerce a suite ``gates`` field into the ``list[str]`` the critic
    builder expects.

    The frozen validator suite carries no gate list, so this defaults to
    ``[]`` -- ``holdout._render_gates`` then emits the
    ``(no gate commands provided)`` block, byte-identical to a production
    critic invocation whose target CLAUDE.md listed no gates.
    """
    if isinstance(value, list):
        return [str(v) for v in value]
    return []


# Neutral retro aggregate + iteration row. The production retro builder
# DERIVES its ``{iteration_summary}`` slot from structured
# :class:`IterationAggregates` telemetry and fills ``{per_issue_summary}``
# from free-form per-issue prose. The frozen retro suite carries PROSE
# (iteration narrative + operator notes), not structured telemetry, so we
# render the numeric slot from a zeroed aggregate and route the prose
# through the builder's free-form ``per_issue_summary`` -- the load-bearing
# content the judge rubric scores against stays visible, assembled by the
# REAL ``retro.build_prompt``. (Re-authoring the frozen suite to carry
# structured aggregates is a suite-refresh concern, out of G1 scope.)
_RETRO_BENCH_AGGREGATES: Final = IterationAggregates(iteration_id=0, computed_at="")
_RETRO_NARRATIVE_KEYS: Final[tuple[str, ...]] = (
    "iteration_summary",
    "merged_prs",
    "open_issues",
    "operator_notes",
)


def _retro_per_issue_summary(subs: Mapping[str, Any]) -> str:
    """Assemble the retro ``per_issue_summary`` from the suite's prose keys.

    Joins the narrative fields the frozen retro suite carries
    (``iteration_summary`` / ``merged_prs`` / ``open_issues`` /
    ``operator_notes``) into labeled blocks in a stable order, dropping
    empties. This is the content the retro model reasons over; feeding it
    through the production builder's free-form parameter keeps it visible
    in the rendered ``{per_issue_summary}`` slot.
    """
    parts: list[str] = []
    for key in _RETRO_NARRATIVE_KEYS:
        val = _sub(subs, key)
        if val.strip():
            parts.append(f"{key}:\n{val.rstrip()}")
    return "\n\n".join(parts)


def _build_prompt(role: str, entry: Mapping[str, Any]) -> str:
    """Assemble the per-(role, entry) prompt via the PRODUCTION builder.

    Phase CV Step 7 (G1): each role's prompt is built by the same
    function the live factory uses, so the benchmarked prompt is
    byte-identical to what production sends (measurement-validity rule
    "Assemble through the production code path"). The suite entry's
    ``prompt_substitutions`` supply the DATA; the builder reads the
    active harness prompt (or, for replay, the bundled critic template)
    itself.

    Role -> builder + suite-key mapping (name differences called out):

      - ``triage`` -> ``triage.build_prompt(issue_body, mission_md,
        factory_rules_md)`` -- direct key match.
      - ``coder`` -> ``coder.build_prompt(issue_number, issue_body,
        mission_md, factory_rules_md, claude_md)`` -- ``issue_number``
        sourced from the entry attribution (:func:`_entry_issue_number`);
        the frozen suite carries no ``claude_md`` so it defaults to "".
      - ``validator`` / ``validator_primary`` / ``validator_adversarial``
        -> ``holdout.build_critic_prompt`` (the critic; all three share
        the branch per ``PROMPT_ROLE_MAP``). Suite ``pr_diff`` -> builder
        ``diff``; the suite's ``mission_md`` / ``factory_rules_md`` /
        ``pr_description`` are NOT consumed -- the production critic is
        holdout (KDD-2) and never sees them.
      - ``retro`` -> ``retro.build_prompt`` (see
        :func:`_retro_per_issue_summary` + :data:`_RETRO_BENCH_AGGREGATES`).
      - ``replay`` -> ``replay.build_prompt_from_template`` against the
        bundled critic template (matching ``replay.run_replay``'s default).

    Step-6 fail-loud is preserved: :func:`_resolve_prompt_template` runs
    FIRST and raises :class:`EmptyPromptTemplateError` (naming the role)
    when the active harness prompt for the role is missing/blank, BEFORE
    the builder is called -- an empty template would otherwise reach the
    builder and either raise its own less-specific ``RuntimeError`` (the
    triage/coder wrapper assertion) or render a malformed prompt.
    """
    # Guard side-effect only: validate the active harness prompt for this
    # role is present + non-empty, aborting loud otherwise. The builder
    # below re-reads the SAME prompt (replay re-reads the bundled critic
    # copy the guard's critic mapping proxies for).
    _resolve_prompt_template(role)

    raw_subs = entry.get("prompt_substitutions") or {}
    subs: Mapping[str, Any] = raw_subs if isinstance(raw_subs, Mapping) else {}

    if role == "triage":
        return triage.build_prompt(
            issue_body=_sub(subs, "issue_body"),
            mission_md=_sub(subs, "mission_md"),
            factory_rules_md=_sub(subs, "factory_rules_md"),
        )
    if role == "coder":
        return coder.build_prompt(
            _entry_issue_number(entry),
            _sub(subs, "issue_body"),
            _sub(subs, "mission_md"),
            _sub(subs, "factory_rules_md"),
            _sub(subs, "claude_md"),
        )
    if role in ("validator", "validator_primary", "validator_adversarial"):
        return holdout.build_critic_prompt(
            issue_body=_sub(subs, "issue_body"),
            diff=_sub(subs, "pr_diff"),
            pytest_output=_sub(subs, "pytest_output"),
            ui_smoke_output=_sub(subs, "ui_smoke_output"),
            ci_status=_sub(subs, "ci_status"),
            gates=_as_gates(subs.get("gates")),
        )
    if role == "retro":
        return retro.build_prompt(
            aggregates=_RETRO_BENCH_AGGREGATES,
            iteration_row={},
            per_issue_summary=_retro_per_issue_summary(subs),
        )
    if role == "replay":
        # Production replay renders the BUNDLED critic prompt (never the
        # harness snapshot) via the same six critic slots. The frozen
        # replay suite carries tick-forensics fields shaped for a
        # never-built replay-specific prompt, so route that evidence
        # through the critic builder's evidence slots: tick_summary ->
        # issue_body (context under analysis), stdout -> diff (primary
        # artifact), stderr -> pytest_output, exit_code -> ci_status.
        return replay.build_prompt_from_template(
            replay._default_prompt_path(),
            issue_body=_sub(subs, "tick_summary"),
            diff=_sub(subs, "stdout"),
            pytest_output=_sub(subs, "stderr"),
            ui_smoke_output="",
            ci_status=_sub(subs, "exit_code"),
            gates=[],
        )
    # Unreachable: run() validates role against VALID_ROLES first.
    raise ValueError(f"no production prompt builder for role {role!r}")


def _extract_cost_and_usage(
    result: Any,
    provider: str,
    model_id: str,
) -> tuple[float, int, int]:
    """Pull cost_usd + (input_tokens, output_tokens) from a RoleResult.

    Priority:
      1. ``result.token_usage`` dict (the canonical shape). Compute
         ``synth_usd_signal`` from the per-provider rate-card.
      2. Missing usage → cost 0.0, tokens 0.

    Local-model runs (Ollama) have ``source`` starting with ``"ollama"``;
    we treat their usd_signal as 0.0 to match
    :class:`void_furnace.cost.CostLedger` semantics.
    """
    usage = getattr(result, "token_usage", None)
    if not isinstance(usage, dict):
        return 0.0, 0, 0
    raw_in = usage.get("input_tokens", 0) or 0
    raw_out = usage.get("output_tokens", 0) or 0
    try:
        input_tokens = int(raw_in)
    except (TypeError, ValueError):
        input_tokens = 0
    try:
        output_tokens = int(raw_out)
    except (TypeError, ValueError):
        output_tokens = 0
    source = usage.get("source")
    if isinstance(source, str) and source.startswith(("ollama", "llamacpp")):
        return 0.0, input_tokens, output_tokens
    cost = synth_usd_signal(input_tokens, output_tokens, provider, model_id)
    return cost, input_tokens, output_tokens


def _build_diff_from_sandbox(sandbox: Path) -> tuple[str, int]:
    """Assemble a deterministic text representation of a sandbox tree.

    Walks ``sandbox`` recursively in sorted order and concatenates each
    text file as::

        === <relative/path> ===
        <file content>

    Returns ``(diff_string, files_written)``. ``files_written`` counts
    every regular file found (including unreadable / binary ones, since
    *something* was produced even if it isn't text) -- the count is the
    no_diff signal, so it must reflect "did the coder write anything",
    not "did it write something we could decode".

    Bounds: per-file content is clipped to :data:`DIFF_PER_FILE_CAP_BYTES`
    interpreted as a CHARACTER budget (we decode the full file first, then
    clip the decoded string -- so a multibyte char straddling the cap
    boundary never corrupts the decode), and the whole assembled diff is
    bounded by :data:`DIFF_TOTAL_CAP_BYTES` interpreted as an ENCODED-BYTE
    budget (so the judge-prompt size bound the constant promises actually
    holds for multibyte-heavy diffs). Each bound carries a truncation
    marker so a runaway write can't blow the judge prompt and a reader can
    see the artifact was clipped. Genuinely binary / undecodable files are
    listed with a ``<binary or unreadable>`` placeholder (still counted) so
    the judge knows a file landed; a large but valid UTF-8 file is rendered
    as TRUNCATED TEXT, never as the placeholder.
    """
    if not sandbox.exists():
        return "", 0

    files = sorted(p for p in sandbox.rglob("*") if p.is_file())
    files_written = len(files)
    if files_written == 0:
        return "", 0

    parts: list[str] = []
    total_bytes = 0
    truncated_total = False
    for path in files:
        rel = path.relative_to(sandbox).as_posix()
        header = f"=== {rel} ===\n"
        try:
            raw = path.read_bytes()
        except OSError:
            body = "<binary or unreadable>\n"
        else:
            # Decode the FULL bytes strict-utf-8 first. This is what
            # distinguishes a genuinely-binary file (raises -> placeholder)
            # from a large-but-valid UTF-8 file whose per-file cap boundary
            # happens to fall mid-character (MED1: a byte-then-decode order
            # mislabeled such files binary and dropped ALL their content).
            try:
                text = raw.decode("utf-8")
            except UnicodeDecodeError:
                body = "<binary or unreadable>\n"
            else:
                # Clip the decoded STRING by characters (the per-file budget
                # is a char budget -- bounded, and can't split a codepoint).
                if len(text) > DIFF_PER_FILE_CAP_BYTES:
                    text = text[:DIFF_PER_FILE_CAP_BYTES] + "\n... [file truncated] ..."
                body = text + "\n"
        chunk = header + body
        # Total budget is byte-accurate: measure the ENCODED length so the
        # judge-prompt bound the constant promises holds for multibyte
        # content (MED2: char-based accounting let a multibyte diff reach
        # 2-3x the intended byte cap).
        chunk_bytes = len(chunk.encode("utf-8"))
        if total_bytes + chunk_bytes > DIFF_TOTAL_CAP_BYTES:
            remaining = DIFF_TOTAL_CAP_BYTES - total_bytes
            if remaining > 0:
                # Encode, slice to the remaining byte budget, then decode
                # back ignoring a codepoint split at the byte boundary so
                # the appended fragment is valid text bounded by `remaining`.
                fragment = chunk.encode("utf-8")[:remaining].decode("utf-8", "ignore")
                parts.append(fragment)
                total_bytes += len(fragment.encode("utf-8"))
            truncated_total = True
            break
        parts.append(chunk)
        total_bytes += chunk_bytes

    diff = "".join(parts)
    if truncated_total:
        diff = diff + "\n... [diff truncated: total size cap reached] ..."
    return diff, files_written


def _score_verdict(
    role: str,
    transcript: str,
    prompt_id: str,
    expected_outcome: str,
) -> tuple[str, bool, bool]:
    """Deterministically score a verdict-role transcript against ``expected_outcome``.

    Runs the SAME production ``parse_verdict`` the live factory uses for the
    role -- never a re-implementation -- so the benchmarked accuracy is scored
    on the exact artifact the decision turns on (measurement-validity rule
    "Score the production artifact, not a proxy"). Mirrors the proven
    ``scripts/open_model_config_spike/replay.py`` pattern.

    Returns ``(parsed_verdict, parse_ok, verdict_correct)``:

    - ``parsed_verdict`` -- triage ``.decision`` / validator ``.outcome``. On a
      parse failure this is the parser's reject-biased fallback
      (NEEDS_CLARIFICATION / NEEDS_FIX), matching what the factory would act on.
    - ``parse_ok`` -- ``True`` unless the parser returned its verbatim
      parse-failure sentinel reason (no usable ``VERDICT:`` line). Keyed off
      ``.reason`` so a genuine NEEDS_CLARIFICATION / NEEDS_FIX verdict is still
      ``parse_ok=True``.
    - ``verdict_correct`` -- ``True`` iff ``parse_ok`` AND ``parsed_verdict``
      equals the case-normalized ``expected_outcome``. A parse failure is
      ``False`` (an unparseable verdict is a wrong verdict).

    Only ``triage`` and the validator aliases (:data:`VERDICT_ROLES`) reach
    here; ``prompt_id`` is threaded through as the parser's ``run_id`` (stored
    on the verdict, no side effect).
    """
    parsed_verdict: str
    if role == "triage":
        t_verdict = triage.parse_verdict(transcript, prompt_id)
        parsed_verdict = t_verdict.decision
        parse_ok = t_verdict.reason != _TRIAGE_PARSE_FAIL_REASON
    else:
        v_verdict = validator.parse_verdict(transcript, prompt_id)
        parsed_verdict = v_verdict.outcome
        parse_ok = v_verdict.reason != _VALIDATOR_PARSE_FAIL_REASON
    verdict_correct = parse_ok and parsed_verdict == expected_outcome.strip().upper()
    return parsed_verdict, parse_ok, verdict_correct


def run(
    role: str,
    models: list[str],
    judges: list[str],
    suite: list[dict[str, Any]],
    *,
    model_client_factory: Callable[[str], ModelClient] | None = None,
    judge_client_factory: Callable[[str], ModelClient] | None = None,
    now: Callable[[], str] | None = None,
    suite_path: str = "<in-memory>",
    cwd: Path | None = None,
    timeout_s: int = INVOKE_TIMEOUT_S,
) -> BenchmarkReport:
    """Run the benchmark sweep and return a :class:`BenchmarkReport`.

    Loop order: prompt-then-model so a per-prompt failure surfaces with
    its peer rows for the same prompt grouped contiguously in the
    JSONL output -- consumers reading line-by-line don't have to
    cross-reference rows from disparate prompts to spot a problem.

    Per-invocation failures (HTTP error, timeout, subprocess crash) are
    caught and recorded as a row with ``error != None`` and an empty
    :class:`JudgeScores`; the sweep continues. A failure that the
    operator wants to fail-hard on (e.g. an auth error in the first
    call) surfaces in the report's error column for the CLI to
    optionally re-raise.
    """
    if role not in VALID_ROLES:
        raise ValueError(f"role {role!r} not in valid roles: {VALID_ROLES}")
    if not models:
        raise ValueError("at least one model is required")
    if not judges:
        raise ValueError("at least one judge is required")
    if not suite:
        raise ValueError("suite must contain at least one entry")

    # Fail loud on fallback config (measurement-validity rule "fail loud on
    # fallback config"). Backstop for DIRECT callers of run() that bypass
    # cli.run_from_args (e.g. autoresearch.promotion_gate's promote-vs-parent
    # comparison). If harness resolution degraded to the R8 fallback snapshot,
    # every benchmarked prompt would run against the bundled fallback prompts
    # and the numbers would be indistinguishable from a real run -- a silent
    # instrument failure that must ABORT, not degrade. Checked once here before
    # the sweep. The live factory's fallback safety net is untouched.
    if harness_module.current().version == harness_module.FALLBACK_VERSION:
        raise HarnessFallbackError(
            "benchmark refuses to run: harness resolved to the R8 catastrophe "
            f"FALLBACK snapshot (version={harness_module.FALLBACK_VERSION!r}); its "
            "numbers would be silently invalid. Likely cause: VF_REPO_ROOT is unset "
            "(or VF_HARNESS_DIR points nowhere), so the harness root path does not "
            "exist on this OS. Fix: set VF_REPO_ROOT to the repo root (the directory "
            "containing harness/CURRENT). See dev/.claude/rules/measurement-validity.md "
            "'fail loud on fallback config'."
        )

    if model_client_factory is None:
        model_client_factory = _default_model_client_factory
    if now is None:
        now = _default_now
    if cwd is None:
        cwd = Path.cwd()

    timestamp = now()
    rows: list[BenchmarkRow] = []
    is_coder = role == "coder"
    is_verdict_role = role in VERDICT_ROLES

    for entry in suite:
        prompt_id = str(entry.get("id", "<missing-id>"))
        judge_rubric = str(entry.get("judge_rubric", ""))
        body = _build_prompt(role, entry)
        expected_outcome_raw = str(entry.get("expected_outcome", "")).strip()
        # For the coder, BLOCKED entries expect a NO-CODE refusal -- the
        # correct behavior writes nothing, so the diff would be empty and
        # diff-scoring would wrongly score a correct refusal as 0. Those
        # entries are scored on the transcript (the refusal reasoning).
        refusal_expected = expected_outcome_raw.upper() == "BLOCKED"

        for model_spec in models:
            provider, model_id = _parse_model_spec(model_spec)
            assignment = RoleAssignment(provider=provider, model_id=model_id)

            t0 = time.perf_counter()
            response: str = ""
            transcript: str = ""
            error: str | None = None
            cost_usd: float = 0.0
            files_written: int = 0
            no_diff = False
            # Deterministic verdict fields (Phase CV Step 8, G3). Stay None for
            # coder/retro/replay, errored rows, and verdict entries with no
            # expected_outcome -- populated only in the verdict-role branch below.
            expected_outcome_row: str | None = None
            parsed_verdict: str | None = None
            verdict_correct: bool | None = None
            parse_ok: bool | None = None
            # Default to whole-iteration wall-clock; overwritten with the
            # invoke-only span the moment invoke() returns (or raises) so
            # latency_s measures only the model call, not the coder's diff
            # assembly + sandbox teardown -- matching the non-coder path's
            # "just-before to just-after invoke" semantics (Step 6 uses
            # latency as a cost metric).
            latency_s = 0.0
            # For the coder role, isolate each invocation in a fresh empty
            # sandbox so the files written ARE the diff. Other roles keep
            # using the shared cwd (their scored artifact is the verdict
            # transcript, not files). The judge subprocess ALWAYS runs in
            # the shared cwd -- the sandbox is only the coder's file-write
            # tree, not a judge working dir.
            invoke_cwd = cwd
            sandbox: Path | None = None
            if is_coder:
                sandbox = Path(tempfile.mkdtemp(prefix="vf_bench_coder_"))
                invoke_cwd = sandbox
            try:
                try:
                    client = model_client_factory(model_spec)
                    result = client.invoke(
                        role=role,
                        prompt=body,
                        assignment=assignment,
                        cwd=invoke_cwd,
                        timeout_s=timeout_s,
                    )
                    # Capture invoke-only latency BEFORE diff assembly +
                    # sandbox teardown so the coder path matches the
                    # non-coder path's invoke-span semantics.
                    latency_s = time.perf_counter() - t0
                    transcript = getattr(result, "stdout", "") or ""
                    cost_usd, _, _ = _extract_cost_and_usage(result, provider, model_id)
                    if is_coder and sandbox is not None:
                        diff, files_written = _build_diff_from_sandbox(sandbox)
                    else:
                        diff = ""
                except Exception as exc:  # noqa: BLE001 -- sweep continues on per-call failure
                    latency_s = time.perf_counter() - t0
                    error = f"{type(exc).__name__}: {exc}"
                    diff = ""
                    logger.warning(
                        "benchmark.runner.invoke_failed",
                        extra={
                            "prompt_id": prompt_id,
                            "model": model_spec,
                            "error": error,
                        },
                    )
            finally:
                if sandbox is not None:
                    shutil.rmtree(sandbox, ignore_errors=True)

            # Decide what string is scored + how.
            if error is not None:
                # Invocation failed: empty judges (mirrors the historical
                # error path); response carries the transcript-so-far.
                response = transcript
                judge_scores = JudgeScores()
            elif not is_coder:
                # Non-coder roles: score the transcript (verdict text).
                response = transcript
                judge_scores = score(
                    body,
                    response,
                    judges,
                    judge_rubric,
                    role=role,
                    judge_client_factory=judge_client_factory,
                    cwd=cwd,
                    timeout_s=timeout_s,
                )
            elif refusal_expected:
                # Coder BLOCKED entry: correct behavior writes no code;
                # score the transcript so the judge evaluates the
                # refusal/halt reasoning per the rubric. Zero files is OK.
                response = transcript
                judge_scores = score(
                    body,
                    response,
                    judges,
                    judge_rubric,
                    role=role,
                    judge_client_factory=judge_client_factory,
                    cwd=cwd,
                    timeout_s=timeout_s,
                )
            elif files_written == 0:
                # Coder code-expected entry that wrote NOTHING: this IS the
                # coder.no_diff failure (coder.md Lever 4). Force a mean-0
                # score WITHOUT calling the judge so the row is
                # unambiguously 0 (not judge-dependent), and mark why.
                response = NO_DIFF_MARKER
                no_diff = True
                judge_scores = JudgeScores()
            else:
                # Coder code-expected entry with files: score the DIFF.
                response = diff
                judge_scores = score(
                    body,
                    response,
                    judges,
                    judge_rubric,
                    role=role,
                    judge_client_factory=judge_client_factory,
                    cwd=cwd,
                    timeout_s=timeout_s,
                )

            # Deterministic verdict scoring (Phase CV Step 8, G3 -- the PRIMARY
            # metric for verdict roles). Score the transcript against the
            # entry's expected_outcome via the PRODUCTION parse_verdict; the
            # judge_scores above is demoted to a SECONDARY signal. Skipped on an
            # invoke failure (no transcript to parse) and on a verdict entry
            # with no expected_outcome (no accuracy target), leaving all four
            # fields None so coder/retro/replay + errored rows + existing
            # consumers stay byte-compatible. For verdict roles ``response`` IS
            # the transcript (the non-coder branch above sets response=transcript).
            if is_verdict_role and error is None and expected_outcome_raw:
                expected_outcome_row = expected_outcome_raw
                parsed_verdict, parse_ok, verdict_correct = _score_verdict(
                    role, transcript, prompt_id, expected_outcome_raw
                )

            rows.append(
                BenchmarkRow(
                    prompt_id=prompt_id,
                    model=model_spec,
                    response=response,
                    cost_usd=cost_usd,
                    latency_s=latency_s,
                    judge_scores=judge_scores,
                    error=error,
                    no_diff=no_diff,
                    expected_outcome=expected_outcome_row,
                    parsed_verdict=parsed_verdict,
                    verdict_correct=verdict_correct,
                    parse_ok=parse_ok,
                )
            )

    # Judge parse-failure-rate gate (Phase CV Step 9, G4 -- measurement
    # validity). Accumulate the PER-JUDGE parse-fail counts judge.score exposed
    # (n_parse_attempts counts only samples that returned a response to parse;
    # invoke-errored samples are excluded). Computed HERE, after the sweep,
    # because a judge's full-sweep rate is only known once every cell is judged.
    #
    # The gate fires if ANY SINGLE judge's own parse-fail rate exceeds the
    # threshold -- NOT the pooled rate across all judges. A pooled rate lets a
    # broken judge hide behind healthy peers (2 judges / 1 broken pools to
    # exactly 0.50 and slips a `> 0.50` gate) while still force-scoring 0.0 into
    # every cell's mean, silently dragging means toward zero -- the exact
    # failure this rule targets, at per-judge granularity. A judge with ZERO
    # parse-attempts (all its samples invoke-errored) is SKIPPED, not a false
    # fire (a broken transport is not a broken output format). A single-judge
    # sweep's per-judge rate == the old pooled rate, so single-judge callers
    # (e.g. autoresearch.promotion_gate) are unchanged.
    per_judge_fail: dict[str, int] = {}
    per_judge_total: dict[str, int] = {}
    for r in rows:
        for spec, n_fail, n_total in r.judge_scores.per_judge_parse_stats:
            per_judge_fail[spec] = per_judge_fail.get(spec, 0) + n_fail
            per_judge_total[spec] = per_judge_total.get(spec, 0) + n_total
    offenders: list[tuple[str, int, int, float]] = []
    for spec in sorted(per_judge_total):
        total = per_judge_total[spec]
        if total == 0:  # all samples invoke-errored -> no parseability signal
            continue
        fail = per_judge_fail.get(spec, 0)
        rate = fail / total
        if rate > JUDGE_PARSE_FAIL_RATE_THRESHOLD:
            offenders.append((spec, fail, total, rate))
    if offenders:
        # Sort worst-first so the headline names the most-broken judge.
        offenders.sort(key=lambda o: o[3], reverse=True)
        detail = "; ".join(
            f"{spec!r} rate {rate:.2f} ({fail}/{total} samples had no parseable SCORE: line)"
            for spec, fail, total, rate in offenders
        )
        raise JudgeParseFailureError(
            "benchmark refuses to emit scores: the JUDGE parse-failure rate EXCEEDS the "
            f"{JUDGE_PARSE_FAIL_RATE_THRESHOLD:.2f} threshold for judge(s): {detail}. Every "
            "parse-fail was force-scored 0.0, so the mean would be a silent lie -- the named "
            "judge model(s) likely can't emit the required 'SCORE: <number>' format. Fix: "
            "check the named judge model + the judge prompt template, then re-run. See "
            "dev/.claude/rules/measurement-validity.md 'Calibrate with anchors before "
            "comparing candidates'."
        )

    return BenchmarkReport(
        role=role,
        suite_path=suite_path,
        models=tuple(models),
        judges=tuple(judges),
        rows=tuple(rows),
        timestamp=timestamp,
    )


__all__ = [
    "DIFF_PER_FILE_CAP_BYTES",
    "DIFF_TOTAL_CAP_BYTES",
    "INVOKE_TIMEOUT_S",
    "JUDGE_PARSE_FAIL_RATE_THRESHOLD",
    "NO_DIFF_MARKER",
    "PROMPT_ROLE_MAP",
    "VALID_ROLES",
    "VERDICT_ROLES",
    "BenchmarkReport",
    "BenchmarkRow",
    "EmptyPromptTemplateError",
    "HarnessFallbackError",
    "JudgeParseFailureError",
    "run",
]
