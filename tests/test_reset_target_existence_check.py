"""Tests for `scripts/reset-target.sh` Bug #53 fix: existence-check uses `--state open`.

The existence-check in step 5 (re-file seed issues) previously used
`gh issue list --state all`, which conflated two distinct scenarios:

  (a) Operator double-click protection within one iteration setup (rare;
      the intended design target). Protected by `--state open` just as well
      since a freshly-created seed issue is always open.

  (b) Preventing legitimate reseed at iteration boundaries (common; broken
      by `--state all`). When iter-N closes its issues and iter-(N+1) needs
      a fresh seed with the same title, `--state all` finds the closed
      iter-N issue and skips reseed.

Bug #53 surfaced at Gen-1 launch 2026-05-20 — reset-target.sh found the
closed iter-1 issues #20-#23 with matching titles and skipped reseed of
all 4. Operator workaround was a manual `gh issue create` loop.

The fix is a 1-line change to `scripts/reset-target.sh:275`. This static
regression test asserts the bytes-on-disk match the fix shape; behavioral
verification of reseed against a real `gh` happens at R9a (single-tick
substrate smoke gate).
"""

from __future__ import annotations

import re
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
RESET_TARGET_SH = REPO_ROOT / "scripts" / "reset-target.sh"


def _read_script() -> str:
    return RESET_TARGET_SH.read_text(encoding="utf-8")


def _strip_comment_lines(script: str) -> str:
    """Return the script with `#`-prefixed comment lines removed.

    Bash comments can appear mid-line after a `#`; we conservatively strip
    only whole lines whose first non-whitespace character is `#`. This keeps
    legitimate `#` characters inside strings (e.g. issue refs in log lines)
    intact, while letting us assert that no executable `--state all` slipped
    through.
    """
    return "\n".join(line for line in script.splitlines() if not line.lstrip().startswith("#"))


def test_existence_check_uses_state_open() -> None:
    """The seed-issue existence check must query `--state open`, not `--state all`.

    Regression guard for bug #53. If a future edit reverts this to
    `--state all` (or any other state expanding to closed issues), seed
    reseed across iteration boundaries silently breaks.
    """
    script = _read_script()

    # The existence-check block is identifiable by the unique `--search "in:title`
    # token + the `--jq` selector. Locate the block and assert it uses --state open.
    existence_check_pattern = re.compile(
        r'gh issue list --repo "\$\{TARGET\}" --state (\S+)\s*\\\s*'
        r'\n\s*--search "in:title \\"\$\{title\}\\""\s+--json title,number\s*\\',
        re.MULTILINE,
    )
    match = existence_check_pattern.search(script)
    assert match is not None, (
        "Could not locate the seed-issue existence-check block in "
        f"{RESET_TARGET_SH}. The block shape may have changed; update this "
        "regression test to match. Bug #53 must still be guarded."
    )
    state = match.group(1)
    assert state == "open", (
        f"Seed-issue existence check uses --state {state!r}, expected 'open'. "
        "Bug #53: --state all blocks reseed against closed prior-iteration "
        "issues. See script comment at L270-277 for full rationale."
    )


def test_no_state_all_in_executable_lines() -> None:
    """No executable line in reset-target.sh may use `--state all`.

    Defensive: if a future edit re-introduces `--state all` for any other
    `gh` invocation (issue list, pr list, etc.), it likely has the same
    bug shape -- iteration-boundary state confusion. Comment lines (the
    historical reference at L275) are permitted.
    """
    script = _read_script()
    executable = _strip_comment_lines(script)
    assert "--state all" not in executable, (
        "Found `--state all` in an executable line of reset-target.sh. "
        "This is the bug #53 shape -- conflates open vs closed for "
        "idempotency / reseed decisions. Use `--state open` instead, or "
        "if `all` is genuinely required, update this regression test with "
        "an explicit allowlist documenting why."
    )


def test_existence_check_comment_documents_reseed_intent() -> None:
    """The existence-check comment must document the open-only intent + reseed rationale.

    Catches the failure mode where the code is correct but the comment is
    stale -- a future reader sees an `open OR closed` comment next to a
    `--state open` call and "fixes" the inconsistency by reverting the
    code. The comment is the source of truth for the rationale; keep it
    aligned with the code.
    """
    script = _read_script()
    # The comment block sits immediately above the gh issue list invocation.
    # Assert it mentions BOTH "currently OPEN" (the rule) and either
    # "reseed" or "closed prior-iteration" (the rationale).
    rule_present = "currently OPEN" in script
    rationale_present = "reseed" in script or "closed prior-iteration" in script
    assert rule_present, (
        "Existence-check comment must mention 'currently OPEN' so future "
        "readers see the contract, not just the implementation. Bug #53."
    )
    assert rationale_present, (
        "Existence-check comment must mention 'reseed' or "
        "'closed prior-iteration' so the rationale survives the next edit. "
        "Bug #53."
    )
