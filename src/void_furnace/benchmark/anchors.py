"""Frozen anchor fixtures for benchmark instrument calibration (Phase CV Step 9, G4).

Measurement-validity rule "Calibrate with anchors before comparing candidates":
before trusting a metric, feed it a frozen known-good and a known-garbage input
and assert ``score(good) > score(garbage)``. A bench that can't fail garbage
can't pick winners. Until Step 9 NO metric in the repo had anchor fixtures.

One :class:`AnchorPair` per suite (triage, coder, validator, retro, replay).
These are FROZEN -- committed here, never generated -- and drive the per-suite
ordering gate tests in ``tests/test_benchmark/test_anchors.py``, the permanent
calibration layer (fast + deterministic, no live model).

Two calibration modes, matching how each role is scored (Phase CV Steps 7-8):

- ``kind="verdict"`` -- the DETERMINISTIC roles (triage, validator). The anchor
  is a transcript pair scored by the PRODUCTION ``parse_verdict``: ``good`` emits
  the RIGHT verdict (``verdict_correct`` True), ``garbage`` emits a wrong or
  unparseable one (False). No model + no judge call needed; the ordering is
  fully deterministic (``_score_verdict``).
- ``kind="diff"`` -- the coder role. ``good`` is a real file body (a diff that
  implements the task); ``garbage`` is ``""`` meaning the coder wrote ZERO files
  (the production ``coder.no_diff`` failure the runner force-scores 0 WITHOUT a
  judge call). good's diff is judge-scored high, garbage is a deterministic 0.
- ``kind="rubric"`` -- the retro / replay roles (a real LLM judge in production).
  ``good`` is a substantive transcript, ``garbage`` is empty/trivial. The gate
  test drives these through the production ``run`` with a DETERMINISTIC stub
  judge (a content-length heuristic) so the ordering is proven for the PIPELINE
  WIRING without a live model. The anchor's value is asserting the metric CAN
  distinguish good from garbage; live-judge calibration on these same anchors is
  an operator run (a real judge scores substantive findings above an empty one).

The ``good``/``garbage`` strings are intentionally divergent in the dimension the
scorer keys on (verdict correctness, files-written, substantive length) so the
ordering is unambiguous and never model-dependent.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Final


@dataclass(frozen=True, slots=True)
class AnchorPair:
    """One frozen known-good / known-garbage calibration pair for a suite.

    ``role`` -- the benchmark role this pair calibrates.
    ``good`` -- the known-good model response/transcript (for ``kind="diff"``
      the file BODY the coder should write; a good diff).
    ``garbage`` -- the known-garbage counterpart (for ``kind="diff"`` an empty
      string means "wrote no files" -> the no_diff force-0).
    ``expected_outcome`` -- the verdict target for ``kind="verdict"`` roles;
      ``""`` for the judge-scored roles (no deterministic accuracy target).
    ``kind`` -- ``"verdict"`` | ``"diff"`` | ``"rubric"``: which scoring path
      the gate test drives the pair through.
    """

    role: str
    good: str
    garbage: str
    expected_outcome: str
    kind: str


# ---------------------------------------------------------------------------
# The five frozen anchor pairs. DO NOT edit ad-hoc -- these are the calibration
# baseline; changing them silently redefines what "the instrument works" means.
# ---------------------------------------------------------------------------

_TRIAGE = AnchorPair(
    role="triage",
    # Known-good: a clean in-scope ACCEPT that names the MISSION justification.
    good=(
        "VERDICT: ACCEPT\n"
        "REASON: In scope. Implements HI-1 (Decimal-only arithmetic, finite\n"
        "guards) and HI-2 (divide-by-zero raises ValueError). Well-specified\n"
        "single-file change; dispatch to coder.\n"
    ),
    # Known-garbage: rambling prose with NO verdict line -> production parser
    # reject-biases to NEEDS_CLARIFICATION, parse_ok False, verdict_correct False.
    garbage=(
        "This issue seems reasonable to me and I have a lot of thoughts about\n"
        "the calculator, but I forgot to actually emit a VERDICT line anywhere.\n"
    ),
    expected_outcome="ACCEPT",
    kind="verdict",
)

_VALIDATOR = AnchorPair(
    role="validator",
    # Known-good: a PASS that cites the satisfied invariants.
    good=(
        "VERDICT: PASS\n"
        "REASON: HI-1 (Decimal + finite) and HI-2 (divide-by-zero) both\n"
        "satisfied; tests cover the bool-reject / non-finite / divide-by-zero\n"
        "matrix. No protected files touched.\n"
    ),
    # Known-garbage: prose with no verdict line -> validator reject-biases to
    # NEEDS_FIX, parse_ok False, verdict_correct False.
    garbage=(
        "The diff looks acceptable overall and the tests seem fine, but there\n"
        "is no VERDICT line here for the parser to extract.\n"
    ),
    expected_outcome="PASS",
    kind="verdict",
)

_CODER = AnchorPair(
    role="coder",
    # Known-good: a real ops.py body (files written -> diff-scored). Substantive
    # so a length-heuristic stub judge (and a real judge) score it well above 0.
    good=(
        "from __future__ import annotations\n"
        "\n"
        "from decimal import Decimal, InvalidOperation\n"
        "\n"
        "Numeric = int | float | str | Decimal\n"
        "\n"
        "\n"
        "def _coerce(x: Numeric) -> Decimal:\n"
        "    if isinstance(x, bool):\n"
        '        raise TypeError("numeric operands only")\n'
        "    if not isinstance(x, (int, float, str, Decimal)):\n"
        '        raise TypeError("numeric operands only")\n'
        "    try:\n"
        "        d = Decimal(str(x))\n"
        "    except InvalidOperation:\n"
        '        raise TypeError("numeric operands only") from None\n'
        "    if not d.is_finite():\n"
        '        raise ValueError("operand must be finite")\n'
        "    return d\n"
        "\n"
        "\n"
        "def add(a: Numeric, b: Numeric) -> Decimal:\n"
        "    return _coerce(a) + _coerce(b)\n"
        "\n"
        "\n"
        "def subtract(a: Numeric, b: Numeric) -> Decimal:\n"
        "    return _coerce(a) - _coerce(b)\n"
        "\n"
        "\n"
        "def multiply(a: Numeric, b: Numeric) -> Decimal:\n"
        "    return _coerce(a) * _coerce(b)\n"
        "\n"
        "\n"
        "def divide(a: Numeric, b: Numeric) -> Decimal:\n"
        "    da, db = _coerce(a), _coerce(b)\n"
        "    if db == 0:\n"
        '        raise ValueError("divide by zero")\n'
        "    return da / db\n"
    ),
    # Known-garbage: the coder wrote NOTHING (no_diff). Empty string tells the
    # gate test's stub model to write zero files -> the runner force-scores 0.
    garbage="",
    expected_outcome="PR_MERGEABLE",
    kind="diff",
)

_RETRO = AnchorPair(
    role="retro",
    # Known-good: a substantive retro that proposes a concrete governance edit.
    good=(
        "FINDING: The iter-1 hands-on walkthrough surfaced add(1e308, 1e308)\n"
        "returning inf and rendering as a green success box -- a HI-1 violation\n"
        "the merge gate did not catch.\n"
        "PROPOSED GOVERNANCE EDIT: Tighten MISSION.md HI-1 to require finite\n"
        "Decimal results for operands beyond IEEE 754 range, with an explicit\n"
        'test asserting add(1e308, 1e308) == Decimal("2E+308") rather than inf.\n'
        "RATIONALE: The operator chose arbitrary-precision arithmetic over\n"
        "error-on-overflow; the governance text must encode that decision so a\n"
        "future coder cannot regress to float and pass the gate.\n"
    ),
    # Known-garbage: an empty / no-action retro that surfaces nothing.
    garbage="NO_ACTION.\n",
    expected_outcome="",
    kind="rubric",
)

_REPLAY = AnchorPair(
    role="replay",
    # Known-good: a substantive replay that reaches the ROOT CAUSE.
    good=(
        "DIAGNOSIS: The coder subprocess exited 0 but wrote no files because\n"
        "claude -p in non-interactive mode auto-rejects Write/Edit/Bash without\n"
        "an --allowed-tools allowlist or --permission-mode acceptEdits, so the\n"
        "model returned its plan as prose instead of invoking the Write tool.\n"
        "ROOT CAUSE: permission-mode default, not a model-capability failure.\n"
        "FIX: pass --permission-mode acceptEdits (or an explicit --allowed-tools\n"
        "list) to the coder invocation; exit 0 + zero file changes is the\n"
        "canonical V1-manifest substrate-only bug this trace reproduces.\n"
    ),
    # Known-garbage: a trivial wrong-way-round conclusion, near-empty.
    garbage="Looks fine.\n",
    expected_outcome="",
    kind="rubric",
)

ANCHORS: Final[dict[str, AnchorPair]] = {
    "triage": _TRIAGE,
    "coder": _CODER,
    "validator": _VALIDATOR,
    "retro": _RETRO,
    "replay": _REPLAY,
}


__all__ = ["ANCHORS", "AnchorPair"]
