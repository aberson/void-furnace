"""Deterministic pre-flight: parse MISSION.md + CLAUDE.md for named artifacts.

This module exists to close retro factory note #1 from
``documentation/retrospectives/2026-05-13-void_furnace_calc.md``:

  PR #8 on void_furnace_calc cited HI-5 (identity test) coverage but
  never added the dedicated test MISSION explicitly named. The critic
  accepted because ``ui.add is ops.add`` happened to be true by
  construction; the holdout critic prompt's six inputs
  (issue_body, diff, pytest_output, ui_smoke_output, ci_status, gates)
  contain no signal that a NAMED artifact was missing.

The pre-flight runs in the validator workflow IMMEDIATELY AFTER the
existing governance read (MISSION.md + CLAUDE.md) AND BEFORE the gate
loop / ``runner_mod.run_role("validator", ...)`` call. Missing-artifact
PRs route to NEEDS_FIX without ever invoking the critic subprocess --
the holdout signature stays untouched (KDD-2) and substrate time is
saved on a deterministically-rejectable path.

THIS IS A MECHANICAL LEXICAL CHECK, NOT A SEMANTIC ONE
-------------------------------------------------------

We grep MISSION.md for canonical artifact-requirement phrasings and
correlate "MISSION names a requirement" with "CLAUDE.md names a path".
We then look for the resolved path/identifier in the PR diff and the
clone's tree.

False-negatives (an artifact "looks named" in MISSION but isn't
actually required, or governance is under-specified and we can't
resolve a path) are acceptable -- those flow through the existing
operator-review path. False-positives (failing a PR that DOES contain
the artifact) are NOT acceptable; that would loop the coder on a
phantom rejection. The CLAUDE.md correlation falls back to a substring
search and ultimately DROPS the artifact if no path resolves -- per
spec, false-negative is preferable to false-positive on under-specified
governance.

Holdout safety
--------------

Nothing in this module is fed to ``holdout.build_critic_prompt``. The
``NamedArtifact`` records produced here are consumed exclusively by the
validator's pre-flight branch; they are never serialized into a critic
input. ``inspect.signature(holdout.build_critic_prompt)`` continues to
enumerate the original six keyword-only params (issue_body, diff,
pytest_output, ui_smoke_output, ci_status, gates).
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from typing import Any, Final, Literal

logger = logging.getLogger(__name__)

# --------------------------------------------------------------------- #
# Regex patterns -- module-level Python source strings (NOT rendered in
# the module's docstring as markdown to avoid backtick collisions).
#
# Pattern precedence matters: ``function named `foo` `` must be tried
# BEFORE the bare ``named `bar` `` pattern (otherwise the bare pattern
# swallows the same span). Each span that matches an earlier pattern is
# excluded from later patterns -- see ``_consume_spans`` below.
# --------------------------------------------------------------------- #

_DEDICATED_OR_REGRESSION_TEST_RE = re.compile(
    r"\b(?:dedicated|regression)\s+test\b",
    re.IGNORECASE,
)
_IN_PATH_RE = re.compile(r"\bin\s+`(?P<path>[^`]+)`")
_FUNCTION_NAMED_RE = re.compile(r"\bfunction\s+named\s+`(?P<name>[^`]+)`")
_NAMED_GENERIC_RE = re.compile(r"\bnamed\s+`(?P<name>[^`]+)`")

# Heuristic regexes for the bare-``named`` pattern.
_DOTTED_IMPORT_RE = re.compile(r"^[a-z_][a-z_0-9]*(\.[a-z_][a-z_0-9]*)+$")

# ``HI-<digits>`` label, used for cited_hi extraction and CLAUDE.md
# correlation fallback search.
_HI_LABEL_RE = re.compile(r"\b(HI-\d+)\b")

# A markdown heading that introduces a NEGATIVE / exclusion context. HI
# labels mentioned under such a heading name invariants the issue
# explicitly does NOT target -- e.g. an ops seed listing "HI-5 identity
# test (Issue 4)" under "## Out of scope". Counting those as cited HIs
# false-rejects clean work: the validator pre-flight then demands the
# excluded HI's named artifact (bug surfaced live 2026-06-01 -- the ops
# seed #65 got NEEDS_FIX for "missing tests/test_hi5_identity.py", an
# HI-5 artifact, despite the issue covering only HI-1/HI-2). We strip
# these sections before extracting cited labels in :func:`cited_his`.
_OUT_OF_SCOPE_HEADING_RE = re.compile(r"^#{1,6}\s+.*out of scope.*$", re.IGNORECASE | re.MULTILINE)
_ANY_HEADING_RE = re.compile(r"^#{1,6}\s", re.MULTILINE)

# CLAUDE.md correlation regexes.
_CLAUDE_DIRECTED_RE = re.compile(r"(?:covers|for|implements)\s+(HI-\d+)")
_BACKTICK_PY_PATH_RE = re.compile(r"`([^`]+\.py)`")


# --------------------------------------------------------------------- #
# Data class
# --------------------------------------------------------------------- #


@dataclass(frozen=True)
class NamedArtifact:
    """A MISSION-named artifact the validator pre-flight expects to find.

    Fields:
      - kind: classification of the artifact for ``find_missing``'s
        matching rule.
      - value: the literal path or identifier to grep for in the diff
        and tree. For ``kind == "test_file"`` artifacts derived from a
        "dedicated test" / "regression test" requirement, this is the
        path adopted from CLAUDE.md correlation (e.g.
        ``"tests/test_hi5_identity.py"``).
      - cited_hi: the most recent ``HI-N`` label seen BEFORE the
        artifact-phrase match in MISSION.md, or ``None`` if no HI label
        preceded the match. Used in the comment-body bullet so the
        operator knows which invariant is missing coverage.
      - source_excerpt: the matched sentence verbatim, to surface in
        the GH comment without paraphrasing.
    """

    kind: Literal["test_file", "function", "module", "path"]
    value: str
    cited_hi: str | None
    source_excerpt: str


# --------------------------------------------------------------------- #
# Helpers
# --------------------------------------------------------------------- #


def _classify_named(value: str) -> Literal["function", "module"]:
    """Heuristic for the bare-``named`` pattern.

    - Ends in ``.py`` -> module
    - Looks like a dotted Python import path (no ``.py``) -> module
    - Otherwise -> function (default for bare identifiers like ``add``)
    """
    if value.endswith(".py"):
        return "module"
    if _DOTTED_IMPORT_RE.match(value):
        return "module"
    return "function"


def _cited_hi_for_offset(mission_md: str, offset: int) -> str | None:
    """Return the most recent ``HI-N`` label before ``offset``, or None.

    Linear scan; consistent with the ``str | None`` dataclass annotation
    (empty string is NOT used).
    """
    last: str | None = None
    for match in _HI_LABEL_RE.finditer(mission_md):
        if match.start() >= offset:
            break
        last = match.group(1)
    return last


def _sentence_excerpt(mission_md: str, match_start: int, match_end: int) -> str:
    """Extract the sentence containing the match.

    Walks back to the previous sentence boundary (``.``, ``!``, ``?``,
    or newline) and forward to the next, then trims. Conservative: we
    cap the slice at ~400 chars to avoid blowing up the comment body
    on multi-paragraph runs.
    """
    start = match_start
    while start > 0 and mission_md[start - 1] not in ".!?\n":
        start -= 1
    end = match_end
    while end < len(mission_md) and mission_md[end] not in ".!?\n":
        end += 1
    # Include the terminating punctuation if present.
    if end < len(mission_md) and mission_md[end] in ".!?":
        end += 1
    excerpt = mission_md[start:end].strip()
    if len(excerpt) > 400:
        excerpt = excerpt[:397].rstrip() + "..."
    return excerpt


def _spans_overlap(a_start: int, a_end: int, b_start: int, b_end: int) -> bool:
    """True iff ``[a_start, a_end)`` overlaps ``[b_start, b_end)``."""
    return a_start < b_end and b_start < a_end


def _correlate_claude_path(
    claude_md: str,
    cited_hi: str | None,
) -> str | None:
    """Walk CLAUDE.md for a ``.py`` path correlated with ``cited_hi``.

    Two-pass search:
      1. Directed regex ``(?:covers|for|implements)\\s+(HI-N)``.
         When the captured HI matches ``cited_hi``, walk THAT line for
         the first backtick-quoted ``.py`` path and adopt it.
      2. Fallback substring search: any line containing both
         ``\\bHI-N\\b`` (with N from cited_hi) AND a backtick-quoted
         ``.py`` path -> adopt the path.

    Returns ``None`` if neither match resolves a path. Per the
    false-negative-preferable-to-false-positive trade-off documented at
    the module top, the caller drops the artifact in that case rather
    than failing the PR.

    When ``cited_hi`` is ``None`` (no HI label preceded the MISSION
    artifact-phrase match), we return ``None`` -- without an HI to
    correlate on, we can't safely pick a path.
    """
    if cited_hi is None:
        return None

    for line in claude_md.splitlines():
        match = _CLAUDE_DIRECTED_RE.search(line)
        if match is None:
            continue
        if match.group(1) != cited_hi:
            continue
        path_match = _BACKTICK_PY_PATH_RE.search(line)
        if path_match is not None:
            return path_match.group(1)

    # Fallback: substring search for any line carrying both the HI label
    # and a backtick-quoted .py path.
    hi_re = re.compile(rf"\b{re.escape(cited_hi)}\b")
    for line in claude_md.splitlines():
        if hi_re.search(line) is None:
            continue
        path_match = _BACKTICK_PY_PATH_RE.search(line)
        if path_match is not None:
            return path_match.group(1)

    return None


# --------------------------------------------------------------------- #
# Public API
# --------------------------------------------------------------------- #


def parse_named_artifacts(
    mission_md: str,
    claude_md: str,
) -> tuple[NamedArtifact, ...]:
    """Return all named artifacts MISSION.md requires the PR to deliver.

    Pattern precedence (evaluated in this order):
      1. ``in `<path>` `` -> ``kind="path"``
      2. ``function named `<name>` `` -> ``kind="function"``
      3. ``named `<name>` `` (excluding spans already matched above)
         -> ``kind="function"`` or ``"module"`` per heuristic
      4. ``dedicated|regression test`` -> requirement marker; the
         actual path is resolved via CLAUDE.md correlation
         (``kind="test_file"``). If correlation can't resolve a path,
         the artifact is dropped (false-negative-preferable trade-off).

    The ``cited_hi`` field is the most recent ``HI-N`` label in
    ``mission_md`` that appears before the artifact-phrase match's
    start offset, or ``None`` if no HI preceded the match.

    Returns artifacts in document order (sorted by match start offset).
    """
    consumed: list[tuple[int, int]] = []
    artifacts: list[tuple[int, NamedArtifact]] = []

    def _record(start: int, end: int, artifact: NamedArtifact) -> None:
        consumed.append((start, end))
        artifacts.append((start, artifact))

    def _already_consumed(start: int, end: int) -> bool:
        return any(_spans_overlap(start, end, c_start, c_end) for c_start, c_end in consumed)

    # Pass 1: ``in `<path>` ``
    for match in _IN_PATH_RE.finditer(mission_md):
        start, end = match.start(), match.end()
        if _already_consumed(start, end):
            continue
        _record(
            start,
            end,
            NamedArtifact(
                kind="path",
                value=match.group("path"),
                cited_hi=_cited_hi_for_offset(mission_md, start),
                source_excerpt=_sentence_excerpt(mission_md, start, end),
            ),
        )

    # Pass 2: ``function named `<name>` ``
    for match in _FUNCTION_NAMED_RE.finditer(mission_md):
        start, end = match.start(), match.end()
        if _already_consumed(start, end):
            continue
        _record(
            start,
            end,
            NamedArtifact(
                kind="function",
                value=match.group("name"),
                cited_hi=_cited_hi_for_offset(mission_md, start),
                source_excerpt=_sentence_excerpt(mission_md, start, end),
            ),
        )

    # Pass 3: bare ``named `<name>` `` -- function-vs-module heuristic.
    for match in _NAMED_GENERIC_RE.finditer(mission_md):
        start, end = match.start(), match.end()
        if _already_consumed(start, end):
            continue
        name = match.group("name")
        kind = _classify_named(name)
        _record(
            start,
            end,
            NamedArtifact(
                kind=kind,
                value=name,
                cited_hi=_cited_hi_for_offset(mission_md, start),
                source_excerpt=_sentence_excerpt(mission_md, start, end),
            ),
        )

    # Pass 4: ``dedicated|regression test`` -> CLAUDE.md correlation.
    for match in _DEDICATED_OR_REGRESSION_TEST_RE.finditer(mission_md):
        start, end = match.start(), match.end()
        if _already_consumed(start, end):
            continue
        cited = _cited_hi_for_offset(mission_md, start)
        path = _correlate_claude_path(claude_md, cited)
        if path is None:
            # Under-specified governance: drop rather than false-positive.
            continue
        _record(
            start,
            end,
            NamedArtifact(
                kind="test_file",
                value=path,
                cited_hi=cited,
                source_excerpt=_sentence_excerpt(mission_md, start, end),
            ),
        )

    artifacts.sort(key=lambda pair: pair[0])
    return tuple(artifact for _, artifact in artifacts)


def _strip_out_of_scope(text: str) -> str:
    """Remove markdown sections whose heading mentions "out of scope".

    Removes from each matching heading line up to the next heading (any
    level) or end of text. Fail-open by design: when in doubt this
    UNDER-counts cited HIs, which is the safe direction per the
    false-negative-preferable-to-false-positive policy at the module top.
    """
    parts: list[str] = []
    pos = 0
    for match in _OUT_OF_SCOPE_HEADING_RE.finditer(text):
        if match.start() < pos:
            # Heading already inside a section we stripped; skip.
            continue
        parts.append(text[pos : match.start()])
        next_heading = _ANY_HEADING_RE.search(text, match.end())
        pos = next_heading.start() if next_heading else len(text)
    parts.append(text[pos:])
    return "".join(parts)


def cited_his(text: str) -> frozenset[str]:
    """Return the set of ``HI-N`` labels cited anywhere in ``text``,
    EXCLUDING any "Out of scope" section.

    The validator pre-flight calls this on the linked ISSUE's spec text
    (title + body) to learn which Hard Invariants the issue declares it
    targets, so artifact enforcement can be scoped to those HIs only
    (see :func:`scope_to_cited_his`). A falsy ``text`` yields an empty
    set. Matching reuses the same ``\\bHI-\\d+\\b`` label regex the
    parser uses for ``cited_hi``, so the producer and consumer agree on
    what an "HI label" is.

    "Out of scope" sections are stripped first (:func:`_strip_out_of_scope`):
    an HI named only to declare it NON-goal (e.g. an ops seed's "Out of
    scope: HI-5 identity test") must not be treated as a cited HI, or the
    pre-flight demands that HI's artifact and false-rejects clean work.
    """
    if not text:
        return frozenset()
    scoped = _strip_out_of_scope(text)
    return frozenset(match.group(1) for match in _HI_LABEL_RE.finditer(scoped))


def scope_to_cited_his(
    artifacts: tuple[NamedArtifact, ...],
    cited: frozenset[str],
) -> tuple[NamedArtifact, ...]:
    """Keep only artifacts whose ``cited_hi`` is among ``cited``.

    :func:`parse_named_artifacts` returns every artifact MISSION names
    across ALL invariants. The validator pre-flight must NOT demand an
    HI's named artifact on a PR that targets a DIFFERENT HI -- doing so
    false-rejects clean work (issue #152: an HI-2 test-only task was
    rejected for missing HI-3's ``st.session_state``). This filter
    narrows the artifact set to the HI(s) the linked issue actually
    cites.

    Drop rules (both per the false-negative-preferable-to-false-positive
    policy documented at the module top):

      - ``cited_hi is None`` -- the artifact isn't tied to any HI, so we
        cannot confirm the issue is targeting it. Dropped.
      - ``cited_hi not in cited`` -- the artifact belongs to an HI the
        issue did not declare. Dropped. This is the #152 fix.

    When ``cited`` is empty (the issue names no HI), the result is empty:
    the pre-flight enforces nothing and defers to the critic. The
    pre-flight is a deterministic backstop, not a gate -- losing it on
    an un-HI-tagged issue is the safe (fail-open) direction.
    """
    return tuple(
        artifact
        for artifact in artifacts
        if artifact.cited_hi is not None and artifact.cited_hi in cited
    )


#: File extensions a MISSION-named artifact must end in to be treated as a
#: FILE (verifiable from the diff/tree PATH lists). The gate is on the VALUE,
#: not the (unreliable) ``kind``: ``st.session_state`` is classified ``path``
#: but is a code SYMBOL, not a file -- enforcing it against path lists always
#: false-flagged it missing (it escalated the single-surface UI #82 twice on
#: 2026-06-02, even after the kind-based skip, because its kind is ``path``).
_FILE_ARTIFACT_SUFFIXES: Final[tuple[str, ...]] = (
    ".py",
    ".sh",
    ".md",
    ".json",
    ".yaml",
    ".yml",
    ".toml",
    ".txt",
    ".cfg",
    ".ini",
    ".lock",
    ".sql",
)


def _is_file_artifact(value: str) -> bool:
    """True iff ``value`` names a FILE (a path, verifiable from path lists).

    A real file artifact either contains a path separator (``tests/...``) or
    ends in a known file extension (``....py``). A bare code symbol like
    ``st.session_state`` or ``add`` has neither -> it is content the critic
    verifies from the diff, not something this path-based pre-flight can check.
    """
    return "/" in value or value.endswith(_FILE_ARTIFACT_SUFFIXES)


def find_missing(
    artifacts: tuple[NamedArtifact, ...],
    diff_paths: list[str],
    tree_paths: list[str],
) -> tuple[NamedArtifact, ...]:
    """Return the subset of ``artifacts`` not present in the diff or tree.

    Only FILE artifacts are enforced -- those whose ``value`` names a file
    (:func:`_is_file_artifact`: has a ``/`` or a known file extension). Present
    iff the literal ``value`` appears in ``diff_paths`` OR ``tree_paths``
    (``git diff --name-only`` / ``git ls-tree --name-only`` -- both PATH lists).

    Non-file artifacts (code SYMBOLS like ``st.session_state`` (HI-3), a
    function/module name) are NOT enforced here. They can never be a substring
    of a path, so checking them always false-flagged them missing -- the bug
    that issue #152's HI-scoping masked and the single-surface UI #82 then hit
    (escalated twice for "missing st.session_state" despite using it 38x).
    The gate is on the VALUE shape, not ``kind``, because ``st.session_state``
    is classified ``path`` yet is a symbol. Symbol/behaviour presence is the
    critic's job (it reads the diff); this deterministic pre-flight is a "did
    the coder create the named FILE" backstop only.
    """
    missing: list[NamedArtifact] = []
    for artifact in artifacts:
        if not _is_file_artifact(artifact.value):
            # A code symbol, not a file -- not verifiable from path lists.
            continue
        present = artifact.value in diff_paths or artifact.value in tree_paths
        if not present:
            missing.append(artifact)
    return tuple(missing)


# --------------------------------------------------------------------- #
# V2 Phase A Step 5: post-merge per-HI compliance analyzer
# --------------------------------------------------------------------- #

# Per-HI verdict shape. The ``Literal`` alias narrows the analyzer's
# internal return values to the three strings the I3 §4 schema uses;
# downstream callers (``iterations.compute_score``) widen it back to
# ``str`` for the JSONL ``hi_breakdown`` dict + SQLite TEXT column,
# which matches the schema. Keep the alias so type-checking on this
# module catches a future typo like ``"PAS"`` at the source.
HIVerdict = Literal["PASS", "FAIL", "N/A"]


def _hi_section_tokens(
    mission_md: str,
    cited_hi: str | None,
    artifact_value: str,
) -> list[str]:
    """Backtick-quoted tokens scoped to the cited-HI bullet in MISSION.

    Defense-1 (I3 §5) wants to test "does the diff reference the symbol
    the named test exercises". The named test's ``source_excerpt`` is
    one sentence -- often the literal "A dedicated test asserts these
    identity equalities" with no backticks. The symbols (e.g.
    ``cli.add is ops.add``) live in the PRECEDING sentence of the same
    HI bullet. We widen the scope to the whole HI section: from
    ``cited_hi``'s first appearance up to the NEXT ``HI-N`` label (or
    end of MISSION). Backtick tokens equal to the artifact's own
    ``value`` (the path) are excluded -- they aren't "evidence" of
    invariant coverage, just of the artifact's existence.
    """
    if cited_hi is None:
        return []
    # Find the first occurrence of the cited HI label.
    label_match = re.search(rf"\b{re.escape(cited_hi)}\b", mission_md)
    if label_match is None:
        return []
    start = label_match.start()
    # Find the next HI-N label after `start`; that bounds the section.
    end = len(mission_md)
    for m in _HI_LABEL_RE.finditer(mission_md, start + len(cited_hi)):
        end = m.start()
        break
    section = mission_md[start:end]
    return [tok for tok in re.findall(r"`([^`]+)`", section) if tok and tok != artifact_value]


def _artifact_substring_evidence(
    artifact: NamedArtifact,
    diff_content: str,
    mission_md: str,
) -> bool:
    """Defense-1 (I3 §5) substring evidence check for ``test_file`` artifacts.

    For HI-N's named test file, the merged diff that adds the file must
    also mention the symbol the test is supposed to exercise. The
    cheapest semantic signal: collect every backtick-quoted token in
    the HI's MISSION bullet (e.g. ``cli.add is ops.add``, ``cli.add``,
    ``ops.add``) and require the diff to contain at least one. Mirrors
    the I3 §5 example -- a tautological ``assert True`` test contains
    none of those tokens.

    Non-``test_file`` artifacts return ``True`` -- defense-1 is the
    test-content tautology defense; function/module/path kinds get the
    plain presence check upstream.
    """
    if artifact.kind != "test_file":
        return True
    tokens = _hi_section_tokens(mission_md, artifact.cited_hi, artifact.value)
    if not tokens:
        # No backtick tokens in the HI section to anchor on -- defense-1
        # can't decide. Fall back to "evidence present" (false-negative
        # over false-positive, matching parser policy at module top).
        return True
    return any(tok in diff_content for tok in tokens)


def _artifact_present_in_pr(
    artifact: NamedArtifact,
    diff_files: list[str],
    diff_content: str,
) -> bool:
    """Reuse ``find_missing`` semantics for a single artifact / single PR."""
    # find_missing operates on a single artifact tuple + path lists; an
    # empty ``missing`` return means present. We pass an empty
    # tree_paths because merged-PR analysis cares about what THIS
    # iteration's PRs ADDED -- pre-existing tree state doesn't count.
    return not find_missing((artifact,), diff_files, [])


def analyze_iteration(
    iteration_id: int,
    mission_md: str,
    claude_md: str,
    merged_prs: list[dict[str, Any]],
) -> dict[str, HIVerdict]:
    """Post-merge per-HI compliance verdicts for an iteration's PRs.

    DO NOT call into ``holdout.py`` or the critic-prompt build path --
    see KDD-2 holdout principle and the
    ``test_analyzer_does_not_touch_critic_path`` AST guardrail in
    ``tests/test_mission_artifacts_analyzer.py``. The analyzer is a
    POST-MERGE retrospective tool that reads MISSION (governance,
    read-only) + merged-PR diffs (factory output). It is structurally
    separate from the pre-merge critic loop.

    For each HI label parsed from MISSION via the existing
    :func:`parse_named_artifacts` (no parser duplication), the verdict
    is:

      - ``"PASS"`` -- the HI's named artifact is present in some merged
        PR's diff AND (for ``test_file`` kind) the diff contains
        substring evidence of the symbol the test is supposed to
        exercise (I3 §5 defense 1).
      - ``"FAIL"`` -- the HI is targeted by this iteration (some
        merged PR cites the HI label in its body/title OR touches the
        named artifact path) but the artifact is absent or fails the
        substring-evidence check.
      - ``"N/A"`` -- no merged PR cites the HI label AND none touch
        the artifact path; the iteration did not aim at this HI.

    HIs from MISSION that have no named artifact (e.g. purely
    behavioural invariants with no path/function/test name) are
    excluded from the result dict -- the analyzer has no deterministic
    signal to offer on them. Callers downstream (``compute_score``)
    treat the absent key as "no signal", not as a FAIL.

    Args:
      iteration_id: for logging only; not used in matching logic.
      mission_md: raw MISSION.md content (same input
        :func:`parse_named_artifacts` consumes).
      claude_md: raw CLAUDE.md content (correlation source for
        ``dedicated|regression test`` artifacts).
      merged_prs: each dict must carry at minimum
        ``{"number": int, "title": str, "body": str,
            "diff_files": list[str], "diff_content": str}``.
        ``compute_score`` is responsible for fetching this from ``gh``.

    Returns:
      ``{"HI-N": "PASS"|"FAIL"|"N/A", ...}``. Keys are HI labels from
      MISSION; HIs without named artifacts are absent (not "N/A").
    """
    logger.debug(
        "mission_artifacts.analyze_iteration iteration_id=%s mission_len=%s prs=%s",
        iteration_id,
        len(mission_md),
        len(merged_prs),
    )

    artifacts = parse_named_artifacts(mission_md, claude_md)

    # Group artifacts by cited HI. Artifacts whose cited_hi is None
    # cannot be tied to a specific HI verdict and are skipped here
    # (the pre-flight `find_missing` would still gate the PR upstream).
    hi_to_artifacts: dict[str, list[NamedArtifact]] = {}
    for artifact in artifacts:
        if artifact.cited_hi is None:
            continue
        hi_to_artifacts.setdefault(artifact.cited_hi, []).append(artifact)

    verdicts: dict[str, HIVerdict] = {}

    for hi_label, hi_artifacts in hi_to_artifacts.items():
        # "Targeted" = any merged PR body/title cites the HI label OR
        # touches one of the named artifact paths/values.
        targeted = False
        # PASS requires every artifact for the HI to be present in
        # SOME merged PR AND (for test_file kind) the diff containing
        # the artifact must also carry substring evidence.
        per_artifact_passes: list[bool] = []
        for art in hi_artifacts:
            present_with_evidence_anywhere = False
            for pr in merged_prs:
                diff_files = _diff_files(pr)
                diff_content = str(pr.get("diff_content") or "")
                if _artifact_present_in_pr(art, diff_files, diff_content):
                    if _artifact_substring_evidence(art, diff_content, mission_md):
                        present_with_evidence_anywhere = True
            per_artifact_passes.append(present_with_evidence_anywhere)

        for pr in merged_prs:
            body = str(pr.get("body") or "")
            title = str(pr.get("title") or "")
            diff_files = _diff_files(pr)
            diff_content = str(pr.get("diff_content") or "")
            cites_label = hi_label in body or hi_label in title
            touches_artifact = any(
                _artifact_present_in_pr(art, diff_files, diff_content) for art in hi_artifacts
            )
            if cites_label or touches_artifact:
                targeted = True
                break

        if not targeted:
            verdicts[hi_label] = "N/A"
        elif all(per_artifact_passes):
            verdicts[hi_label] = "PASS"
        else:
            verdicts[hi_label] = "FAIL"

    return verdicts


def _diff_files(pr: dict[str, Any]) -> list[str]:
    """Normalize a PR dict's ``diff_files`` to ``list[str]``."""
    raw = pr.get("diff_files") or []
    if not isinstance(raw, list):
        return []
    return [str(p) for p in raw if isinstance(p, str)]
