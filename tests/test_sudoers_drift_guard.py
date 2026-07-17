"""Drift guard: the two sudoers-writing scripts must agree byte-for-byte.

Two scripts now write `/etc/sudoers.d/factory-systemctl`:

  - `scripts/bootstrap-vps.sh` (step 5: full-host provision)
  - `scripts/extend-factory-sudoers.sh` (delta-only re-apply to a live host)

Both use a `diff -q` guard against the on-disk file to decide whether to
re-write. If the literal `sudoers_content` heredoc bodies in the two scripts
diverge, running them alternately would thrash the substrate file: each run
would see "drift" against the previous run's content and rewrite it back to
its own version. The thrash is invisible until visudo validation diverges
or an audit shows oscillating file timestamps.

This test asserts:
  1. The two heredoc bodies are byte-identical.
  2. Both bodies include the timer enable/disable commands added in build-step b0.
  3. No third script in `scripts/` writes the same sudoers file — adding a
     third writer would bypass the two-script equality assertion entirely.
"""

from __future__ import annotations

import re
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = REPO_ROOT / "scripts"
BOOTSTRAP_SH = SCRIPTS_DIR / "bootstrap-vps.sh"
EXTEND_SH = SCRIPTS_DIR / "extend-factory-sudoers.sh"
SUDOERS_FILENAME = "factory-systemctl"
KNOWN_SUDOERS_WRITERS = frozenset({BOOTSTRAP_SH.name, EXTEND_SH.name})

# Matches `sudoers_content='...'` where the closing `'` sits on a line by
# itself (i.e. the literal ends with a newline immediately before the closing
# quote). Captures everything between the opening quote and the closing quote,
# preserving the trailing newline. Single-line `sudoers_content='...'` forms
# are intentionally not matched -- the canonical shape ends with a literal
# newline so the file on disk ends with one.
_HEREDOC_RE = re.compile(
    r"sudoers_content='(?P<body>.*?\n)'\s*$",
    re.DOTALL | re.MULTILINE,
)


def _extract_sudoers_content(script_path: Path) -> str:
    text = script_path.read_text(encoding="utf-8")
    matches = _HEREDOC_RE.findall(text)
    assert len(matches) == 1, (
        f"Expected exactly ONE `sudoers_content='...'` heredoc in {script_path}, "
        f"found {len(matches)}. The drift guard relies on a single canonical "
        "definition per script; multiple matches mean a maintainer added a "
        "second `sudoers_content=` literal that would silently shadow the first."
    )
    body = matches[0]
    assert body.endswith("\n"), (
        f"sudoers_content in {script_path} must end with a literal newline — "
        "sudoers files require one. Re-check the canonical shape (closing "
        "quote on its own line, preceded by a newline)."
    )
    return body


def test_sudoers_content_byte_identical_across_scripts() -> None:
    """bootstrap-vps.sh and extend-factory-sudoers.sh must hold byte-identical sudoers_content."""
    body_from_bootstrap = _extract_sudoers_content(BOOTSTRAP_SH)
    body_from_extend = _extract_sudoers_content(EXTEND_SH)
    assert body_from_bootstrap == body_from_extend, (
        "sudoers_content drift: bootstrap-vps.sh and extend-factory-sudoers.sh "
        "have diverged -- re-sync them or the substrate file will thrash on "
        "alternate runs"
    )


def test_sudoers_content_includes_timer_enable_disable() -> None:
    """Both scripts' sudoers_content bodies must grant NOPASSWD for timer enable/disable.

    Catches the "I forgot to add them at all" case: even if both scripts agree
    on a body, that body must include the two commands build-step b0 added.

    Checks BOTH scripts independently so that if the drift-equality test fails
    for some reason, the operator still learns which script(s) are missing the
    required commands.
    """
    for script_path in (BOOTSTRAP_SH, EXTEND_SH):
        body = _extract_sudoers_content(script_path)
        assert "disable --now void_furnace.timer" in body, (
            f"sudoers_content in {script_path} is missing "
            "`/bin/systemctl disable --now void_furnace.timer`. "
            "Build-step b0 must grant NOPASSWD for the timer-pause command."
        )
        assert "enable --now void_furnace.timer" in body, (
            f"sudoers_content in {script_path} is missing "
            "`/bin/systemctl enable --now void_furnace.timer`. "
            "Build-step b0 must grant NOPASSWD for the timer-resume command."
        )


def test_no_third_script_writes_factory_systemctl_sudoers() -> None:
    """No script outside the known two-writer set may reference factory-systemctl.

    The drift-equality test compares exactly two scripts. If a future maintainer
    adds a third `scripts/*.sh` that also writes `/etc/sudoers.d/factory-systemctl`,
    that third writer would bypass the two-script assertion entirely and could
    silently drift from the canonical content. This test fails loudly if any
    new writer appears, forcing the maintainer to either fold it into the
    existing equality check or justify removing the guard.
    """
    discovered_writers: set[str] = set()
    for sh_path in SCRIPTS_DIR.rglob("*.sh"):
        try:
            text = sh_path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        if SUDOERS_FILENAME in text:
            discovered_writers.add(sh_path.name)

    unexpected = discovered_writers - KNOWN_SUDOERS_WRITERS
    assert not unexpected, (
        f"Unexpected script(s) reference `{SUDOERS_FILENAME}`: {sorted(unexpected)}. "
        f"Known writers are {sorted(KNOWN_SUDOERS_WRITERS)}. A third writer "
        "would bypass the two-script drift-equality assertion. Either fold the "
        "new script into tests/test_sudoers_drift_guard.py (extending the equality "
        "check to all writers) or remove the reference."
    )
    missing = KNOWN_SUDOERS_WRITERS - discovered_writers
    assert not missing, (
        f"Expected sudoers writer(s) {sorted(missing)} no longer reference "
        f"`{SUDOERS_FILENAME}` — has a script been renamed or had its sudoers "
        "block deleted? Update KNOWN_SUDOERS_WRITERS in this test if intentional."
    )
