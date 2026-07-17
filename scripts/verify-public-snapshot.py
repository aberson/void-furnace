"""Public-snapshot verification gate (Phase OSS Step 6 / OSS6).

A fail-loud auditor that runs over a BUILT public snapshot (the output of
``scripts/build-public-snapshot.py``) and exits non-zero on any leak. It is
the belt-and-suspenders check before a snapshot is pushed to a fresh public
repo: even if the builder or the exclude manifest drift, this gate catches
the leak.

Run it::

    uv run python scripts/verify-public-snapshot.py --type factory <snapshot-dir>
    uv run python scripts/verify-public-snapshot.py --type calc   <snapshot-dir>

Exit 0 = clean. Exit 1 = at least one finding (every finding is printed;
the gate collects ALL findings across all assertion classes before exiting
so an operator sees the full list, not just the first).

Assertion classes (each is a check; a violation is a Finding)
-------------------------------------------------------------
1. No secret patterns -- high-signal secret SHAPES (Anthropic/OpenAI
   ``sk-``, GitHub PAT/OAuth ``gh[pousr]_...``, AWS ``AKIA...``, PEM
   private-key blocks, ``CLAUDE_CODE_OAUTH_TOKEN=<value>``, generic
   ``api_key``/``token``/``secret`` assigned a long literal). Tuned to PASS
   on obvious placeholders (``<your-token>``, ``...``, ``xxx``, ``example``)
   so a clean snapshot (the real repo holds only placeholders) does not
   false-positive.
2. All manifest-excluded paths absent -- load the manifest for ``--type``
   and assert NO shipped file matches an in-scope exclude pattern (a
   surviving exclude is a builder/verifier disagreement).
3. Calc constitution absent (calc) -- ``MISSION.md`` / ``FACTORY_RULES.md``
   / ``CLAUDE.md`` must not appear anywhere in a calc snapshot.
4. No dangling constitution refs (calc) -- no shipped file may link to
   ``MISSION.md`` / ``FACTORY_RULES.md`` / ``CLAUDE.md`` (they are omitted,
   so the link resolves to a file ABSENT from the snapshot). A named,
   constitution-specific subset of class 8; reported with a constitution
   message and DEDUPED against #8 so a single dangling link is reported once.
5. ``ci.yml`` free of inline secrets -- ``.github/workflows/ci.yml`` (if
   present) may only reference secrets via ``${{ secrets.* }}``.
6. No cross-project references -- shipped ``.claude/skills/`` + docs must
   not name OTHER private workspace projects. The denylist of names is
   OPERATOR-LOCAL config (``snapshot-cross-project-names.txt``, excluded from
   the snapshot), so this gate never hardcodes/ships an operator's private
   project portfolio; with no config present the check is inactive (announced).
   void_furnace / void_furnace_calc are SELF and never listed.
7. [Step 5 folded-in] Verbatim calc-constitution in the FACTORY snapshot --
   flag files that reproduce the calc constitution VERBATIM (a precise
   signature, not loose concept mentions).
8. [Step 5 folded-in] No dangling links -- a relative/markdown link in a
   shipped text file is DANGLING iff its resolved target is ABSENT from the
   built snapshot tree (filesystem TRUTH, not pattern-matching). This
   naturally exempts re-stubbed prompt paths (the stub file EXISTS at the
   excluded path) and flags genuinely-omitted targets. A link whose resolved
   target lies under a manifest DIRECTORY-PREFIX exclude (e.g.
   documentation/archive/, documentation/ideas/) is an INTENTIONAL omission in
   a curated export and is NOT flagged -- the manifest is the documented record
   of that choice. Only directory-prefix excludes are honored (not bare
   basename globs), so a broken link whose basename merely collides with a glob
   is still reported; and targets absent for any other reason (dead images,
   stale paths) remain rot. Class 4 is the constitution-specific subset; #8
   skips any (file, target) pair #4 already reported so it is reported once.

Single source of truth: the manifest format / matching helpers and the stub
marker are IMPORTED from the builder module (loaded by path because the
builder is dash-named). The verifier never re-implements manifest matching.
See dev/.claude/rules/code-quality.md ("one source of truth", "grep all
downstream consumers").

Stdlib only (argparse, pathlib, re, importlib); no deps.
"""

from __future__ import annotations

import argparse
import importlib.util
import re
import sys
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from types import ModuleType

# --- single source of truth: load the builder module by path -------------

# The builder is dash-named (``build-public-snapshot.py``), not a valid
# Python module name, so importlib-load it by path -- the same technique the
# builder's own test suite uses. We REUSE the builder's ``load_manifest`` /
# ``path_excluded`` (manifest semantics) and ``STUB_PROMPT_MARKER`` (the stub
# sentinel) so the verifier and builder can never disagree on what an exclude
# pattern means. Resolved relative to THIS file so cwd does not matter.
_BUILDER_PATH = Path(__file__).resolve().parent / "build-public-snapshot.py"


def _load_builder() -> ModuleType:
    """Load the dash-named builder script as a module via importlib."""
    spec = importlib.util.spec_from_file_location("build_public_snapshot", _BUILDER_PATH)
    if spec is None or spec.loader is None:  # pragma: no cover -- defensive
        raise RuntimeError(f"could not load builder module from {_BUILDER_PATH}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


_BUILDER = _load_builder()

# Re-export the builder primitives we depend on (one source of truth).
load_manifest = _BUILDER.load_manifest
path_excluded = _BUILDER.path_excluded
STUB_PROMPT_MARKER: str = _BUILDER.STUB_PROMPT_MARKER
# The factory prompt-exclusion globs. The builder EXCLUDES the real bytes at
# these paths but then RE-CREATES a marker-bearing stub at the same path
# (so a cloner's harness loader still functions). A stub occupying an
# excluded prompt path is therefore EXPECTED, not a leak -- class 2 exempts
# it (see _is_legitimate_stub). Imported, not re-declared, so the exempt set
# can never drift from the builder's exclude/stub set.
FACTORY_STUB_PROMPT_GLOBS: tuple[str, ...] = _BUILDER.FACTORY_STUB_PROMPT_GLOBS
_fnmatch = _BUILDER.fnmatch
# The directory-prefix half of the manifest matching rule, reused (not
# re-implemented) so the class-8 "intentional omission" check cannot drift from
# the builder's exclusion semantics. See dev/.claude/rules/code-quality.md.
matches_dir_prefix = _BUILDER.matches_dir_prefix

# --- finding model -------------------------------------------------------


@dataclass(frozen=True)
class Finding:
    """One verification failure: which assertion class + the offending file."""

    cls: str  # short assertion-class id, e.g. "secret-pattern"
    path: str  # repo-relative POSIX path of the offending file (or "" for repo-level)
    detail: str  # human-readable description of the violation

    def render(self) -> str:
        where = self.path or "<snapshot>"
        return f"[{self.cls}] {where}: {self.detail}"


# --- constants -----------------------------------------------------------

# The three calc-constitution doc basenames (classes 3, 4).
_CONSTITUTION_DOCS: tuple[str, ...] = ("MISSION.md", "FACTORY_RULES.md", "CLAUDE.md")

# The gate's OWN machinery. These files contain the detection-pattern strings
# (secret SHAPES for class 1, constitution SIGNATURE strings for class 7) and
# planted test fixtures (fake `ghp_...` / `sk-ant-...` tokens, sample governance
# blocks) BY NECESSITY -- a gate that detects secret/constitution shapes must
# name those shapes in its source and exercise them in its tests. Flagging them
# is a guaranteed false positive: the strings are code/test data, never a real
# leak. Exempt ONLY from class 1 (secret) and class 7 (verbatim constitution);
# every other class (dangling links, cross-project refs, ...) still applies.
# Repo-relative POSIX paths; matched exactly. Kept minimal + explicit so the
# exemption can never silently widen to a file that should be scanned.
_SELF_MACHINERY: frozenset[str] = frozenset(
    {
        "scripts/verify-public-snapshot.py",
        "tests/test_verify_public_snapshot.py",
    }
)

# Other private workspace projects (class 6) are OPERATOR-LOCAL config, NOT
# hardcoded here -- the public snapshot must not ship the operator's private
# project portfolio. The names load at runtime from a sidecar config file
# (default: <repo-root>/snapshot-cross-project-names.txt; one name per line,
# `#` comments) which the manifest EXCLUDES from the snapshot. A public clone
# ships without that file, so class 6 is INACTIVE until the cloner adds their
# own (see snapshot-cross-project-names.example.txt). void_furnace /
# void_furnace_calc are SELF and never belong in the list. Matching is
# word-boundary, case-insensitive.
_CROSS_PROJECT_CONFIG_NAME = "snapshot-cross-project-names.txt"


def load_cross_project_names(config_path: Path | None) -> tuple[str, ...]:
    """Load the class-6 private-project names from ``config_path``.

    One name per line; blank lines and ``#``-comment lines are skipped. Returns
    an empty tuple if ``config_path`` is None or the file is absent -- class 6
    is then a no-op (the expected state for a public clone that has not added
    its own config). Never raises on a missing file.
    """
    if config_path is None or not config_path.is_file():
        return ()
    names: list[str] = []
    for raw in config_path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if line and not line.startswith("#"):
            names.append(line)
    return tuple(names)


def _resolve_cross_project_config(arg: str | None) -> Path | None:
    """Pick the cross-project-names config: ``--cross-project-names``, else the
    repo-root default, else None (class 6 then inactive).

    Resolved relative to THIS script so the operator's repo-root config is found
    regardless of cwd; the snapshot dir is deliberately NOT consulted (the file
    is manifest-excluded, so a built snapshot never carries it).
    """
    if arg is not None:
        path = Path(arg)
        return path if path.is_file() else None
    repo_root_config = Path(__file__).resolve().parent.parent / _CROSS_PROJECT_CONFIG_NAME
    return repo_root_config if repo_root_config.is_file() else None


# File extensions we treat as binary and skip for text scans (classes 1, 4,
# 6, 7, 8). Conservative -- anything not in here is read as utf-8 text.
_BINARY_SUFFIXES: frozenset[str] = frozenset(
    {
        ".png",
        ".jpg",
        ".jpeg",
        ".gif",
        ".ico",
        ".pdf",
        ".zip",
        ".gz",
        ".tar",
        ".whl",
        ".woff",
        ".woff2",
        ".ttf",
        ".otf",
        ".db",
        ".sqlite",
        ".sqlite3",
        ".pyc",
        ".so",
        ".dll",
        ".exe",
    }
)

# --- class 1: secret patterns --------------------------------------------

# Label for the generic credential-assignment pattern. Hoisted so the
# code-expression screen (only relevant to this pattern) can name it.
_GENERIC_CRED_LABEL = "generic credential assignment"

# An UNQUOTED RHS that is a Python attribute access or call expression
# (``self._resolve_api_key``, ``verdict_match.group``) is CODE, not a secret
# literal -- screened out for the generic pattern only. A quoted value is a
# literal and kept (a quoted secret-shaped string warrants a flag).
_CODE_EXPR_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*)+$")

# High-signal secret SHAPES. Each entry is (label, compiled regex). Tuned to
# match real credential shapes while a clean snapshot (placeholders only)
# passes -- _match_is_placeholder() screens obvious placeholders + code out.
_SECRET_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    # Anthropic / OpenAI keys: sk-... and sk-ant-... (>=20 body chars).
    ("anthropic/openai key", re.compile(r"\bsk-(?:ant-)?[A-Za-z0-9_-]{20,}")),
    # GitHub PAT / OAuth / refresh / server / user tokens.
    ("github token", re.compile(r"\bgh[pousr]_[A-Za-z0-9]{20,}")),
    # AWS access key id.
    ("aws access key id", re.compile(r"\bAKIA[0-9A-Z]{16}\b")),
    # PEM private key block.
    ("private key block", re.compile(r"-----BEGIN(?: [A-Z0-9]+)* PRIVATE KEY-----")),
    # CLAUDE_CODE_OAUTH_TOKEN assigned a non-empty value (not a placeholder).
    (
        "oauth token assignment",
        re.compile(r"CLAUDE_CODE_OAUTH_TOKEN\s*[=:]\s*['\"]?(?P<val>[^\s'\"#]+)"),
    ),
    # Generic api_key / api-key / apikey / token / secret assigned a LONG
    # literal (>=16 chars of credential-shaped body). The length + charset
    # gate keeps short demo values and placeholders out. The optional
    # ``quote`` group lets _match_is_placeholder screen UNQUOTED code
    # expressions (e.g. ``api_key = self._resolve_api_key()``) which are not
    # secret literals -- see _looks_like_code_expr.
    (
        _GENERIC_CRED_LABEL,
        re.compile(
            r"""(?ix)
            \b(?:api[_-]?key|apikey|access[_-]?token|auth[_-]?token|token|secret|password|passwd)
            \s*[=:]\s*
            (?P<quote>['"]?)(?P<val>[A-Za-z0-9_\-./+]{16,})(?P=quote)
            """
        ),
    ),
)

# Obvious-placeholder allowlist: if the credential-shaped *value* is one of
# these (or contains a placeholder marker), it is NOT a secret. Keeps a clean
# snapshot -- which the plan §2 audit confirmed holds only placeholders --
# passing. Case-insensitive substring/equality checks.
_PLACEHOLDER_MARKERS: tuple[str, ...] = (
    "...",
    "xxx",
    "your-",
    "your_",
    "yourtoken",
    "yourkey",
    "youractual",
    "<",  # e.g. <your-token>, <token-here>
    ">",
    "placeholder",
    "example",
    "redacted",
    "should-be-ignored",
    "should_be_ignored",
    "dummy",
    "fake",
    "changeme",
    "change-me",
    "todo",
    "abcdef",  # canonical doc filler
    "sk-ant-...",
    "ghp_...",
    "12345",
    # Obvious test-fixture dummies (e.g. sk-test-this-must-not-be-read,
    # secret-token-xyz). Narrow enough not to mask a real high-entropy token
    # (real PAT/key bodies are not hyphen-delimited test words).
    "test-",
    "-test",
    "xyz",
    "must-not-be-read",
    "do-not-use",
    "donotuse",
    "notreal",
    "not-real",
    "sample",
)


def _value_is_placeholder(value: str) -> bool:
    """True if a credential-shaped value is an obvious placeholder."""
    lowered = value.lower()
    return any(marker in lowered for marker in _PLACEHOLDER_MARKERS)


def _match_is_placeholder(match: re.Match[str], line: str, label: str) -> bool:
    """True if a secret-pattern match should be screened out (not a real leak).

    Screens:
      * a named ``val`` group whose value is an obvious placeholder;
      * the surrounding line carrying an obvious-placeholder marker (covers
        the no-named-group patterns like ``sk-...`` / ``ghp_...`` where the
        body itself reads like filler, e.g. ``sk-ant-xxxxxxxxxxxxxxxxxxxx``);
      * for the GENERIC credential pattern only, an UNQUOTED value that is a
        Python attribute/call expression (``self._resolve_api_key``) -- that
        is code, not a secret literal.
    """
    groups = match.groupdict()
    val = groups.get("val")
    if val is not None and _value_is_placeholder(val):
        return True
    # The literal matched text itself + the full line, screened for markers.
    if _value_is_placeholder(match.group(0)) or _value_is_placeholder(line):
        return True
    # Generic-pattern code-expression screen: an unquoted dotted/callable RHS
    # is a Python expression, not a credential literal.
    if label == _GENERIC_CRED_LABEL and val is not None and not groups.get("quote"):
        if _CODE_EXPR_RE.match(val):
            return True
    return False


def _scan_secret_patterns(rel: str, text: str) -> list[Finding]:
    findings: list[Finding] = []
    for lineno, line in enumerate(text.splitlines(), start=1):
        for label, pattern in _SECRET_PATTERNS:
            for match in pattern.finditer(line):
                if _match_is_placeholder(match, line, label):
                    continue
                findings.append(
                    Finding(
                        cls="secret-pattern",
                        path=rel,
                        detail=f"line {lineno}: {label} (matched {match.group(0)!r})",
                    )
                )
    return findings


# --- class 4 / 8: dangling links ----------------------------------------

# Markdown link target  -> [text](target)  and bare reference-style targets.
_MD_LINK = re.compile(r"\]\(\s*(?P<target>[^)\s]+?)\s*(?:\s+\"[^\"]*\")?\)")

# Only MARKDOWN / text-doc files carry doc cross-links (class 8 is about doc
# cross-references). Code files (``.py`` / ``.ts`` / ...) contain ``](`` only
# inside string literals / f-strings (``{pr_url}``) and source -- never real
# markdown links -- so the link-extractor must SKIP them outright. Suffix-gated.
_DOC_LINK_SUFFIXES: frozenset[str] = frozenset({".md", ".markdown", ".rst", ".txt"})

# Strips fenced code blocks (``` ... ```) so a ``](`` inside an EXAMPLE code
# block in a markdown file is not extracted as a link. Multiline + dotall so a
# fence spans lines; non-greedy so adjacent fences don't merge. Both ``` and ~~~
# fence styles are recognized.
_FENCED_CODE_BLOCK = re.compile(r"(?ms)^[ \t]*(?:```|~~~).*?^[ \t]*(?:```|~~~)[ \t]*$")

# Strips inline code spans (`` `...` ``) so a ``](`` inside an inline example
# (e.g. a doc showing ``[x](y)`` literally) is not extracted. Single-line.
_INLINE_CODE_SPAN = re.compile(r"`[^`\n]*`")


def _under_excluded_dir(resolved: str, patterns: Iterable[str]) -> bool:
    """True iff ``resolved`` lies at or under a DIRECTORY-PREFIX exclude pattern.

    Only directory-prefix patterns (those ending in ``/``, e.g.
    ``documentation/archive/``) count here -- those name a whole curated-out
    tree, so a link INTO that tree is an intentional omission in the export.
    Bare basename/glob excludes (e.g. ``plan.md``) are deliberately NOT honored:
    they would mask a genuinely-broken link whose basename merely collides with
    an exclude glob (e.g. a stale ``feature-x/plan.md`` link), which is real
    doc-rot the gate must still report. Delegates to the builder's
    :func:`matches_dir_prefix` (single source of truth for the rule shape).
    """
    return any(matches_dir_prefix(resolved, pat) for pat in patterns)


def _is_path_shaped(target: str) -> bool:
    """True if ``target`` looks like a real relative-path link target.

    A genuine local link target either contains a ``/`` (a path) or is a bare
    filename WITH AN EXTENSION (``README.md``). Rejects code-fragment noise the
    ``](`` regex catches inside source / example code: bare identifiers
    (``arg``, ``payload``), f-string / template fragments (``{pr_url}``), and
    anything carrying whitespace. Keeps existence-based #8 from chasing targets
    that were never paths to begin with.
    """
    if not target or any(ch in target for ch in (" ", "\t", "{", "}")):
        return False
    if "/" in target:
        return True
    # No slash -> only a bona-fide filename (has a non-empty extension) counts.
    return bool(PurePosixPath(target).suffix)


def _link_targets(referrer_rel: str, text: str) -> list[str]:
    """Return raw markdown link targets in a DOC file (deduped, ordered).

    Three filters keep class 8 from misfiring on code fragments:
      1. Only MARKDOWN / text-doc files are scanned (``.md`` / ``.markdown`` /
         ``.rst`` / ``.txt``); a ``](`` in a ``.py`` / ``.ts`` / ... file is
         source, not a doc link, so those files yield no targets.
      2. Fenced code blocks and inline code spans are stripped before matching
         so a ``](`` inside EXAMPLE code in a markdown file is not extracted.
      3. Each candidate target must be path-shaped (:func:`_is_path_shaped`):
         contains a ``/`` or a filename with an extension; bare identifiers,
         ``{template}`` fragments, and whitespace-bearing strings are rejected.
    """
    if PurePosixPath(referrer_rel).suffix.lower() not in _DOC_LINK_SUFFIXES:
        return []
    # Drop code blocks/spans so ``](`` inside example code is not seen as a link.
    scrubbed = _FENCED_CODE_BLOCK.sub("", text)
    scrubbed = _INLINE_CODE_SPAN.sub("", scrubbed)
    seen: dict[str, None] = {}
    for m in _MD_LINK.finditer(scrubbed):
        target = m.group("target")
        if _is_path_shaped(target):
            seen.setdefault(target, None)
    return list(seen)


def _normalize_link_target(referrer_rel: str, target: str) -> str | None:
    """Resolve a markdown link target to a snapshot-relative POSIX path.

    Returns None for non-path targets (URLs, anchors, mailto). Strips a
    trailing ``#anchor`` / ``?query``. Resolves ``./`` and ``../`` against the
    referrer's directory so a relative link is comparable to the excluded set.
    """
    t = target.strip()
    if not t:
        return None
    # External / anchor-only / scheme targets are never local-file links.
    if t.startswith(("#", "mailto:")) or "://" in t:
        return None
    # Drop anchor / query suffix.
    t = t.split("#", 1)[0].split("?", 1)[0]
    if not t:
        return None
    base = PurePosixPath(referrer_rel).parent
    # Absolute-from-root links (leading "/") resolve from snapshot root.
    if t.startswith("/"):
        candidate = PurePosixPath(t.lstrip("/"))
    else:
        candidate = base / t
    # Manually normalize "." / ".." without touching the filesystem.
    parts: list[str] = []
    for part in candidate.parts:
        if part == ".":
            continue
        if part == "..":
            if parts:
                parts.pop()
            continue
        parts.append(part)
    return str(PurePosixPath(*parts)) if parts else None


# --- class 7: verbatim calc-constitution signature -----------------------

# A file REPRODUCES the calc constitution verbatim if EITHER signature holds.
# These strings appear only in actual reproductions, never in a plain concept
# mention (e.g. a wiki sentence "the three-doc constitution governs calc").
#
# Signature A: the FACTORY_RULES.md protected-files heading AND the CLAUDE.md
#   gate-commands line together (covers documentation/appendix/A-...md, which
#   reproduces all three docs).
_SIG_PROTECTED_FILES = "Protected files (factory MUST NOT modify)"
_SIG_GATE_COMMANDS = "Gate commands (validator runs verbatim"

# Signature B: the full HI-1..HI-6 hard-invariant block reproduced (each
# invariant present as "HI-N:"). Covers tests/fixtures/mission_md.txt, which
# reproduces the MISSION.md invariants but not the FACTORY_RULES heading.
#
# The HI block ALONE is NOT enough to flag (low-bug fix): a legitimate doc may
# enumerate the six invariants in prose ("HI-1: ..., HI-2: ...") without
# reproducing the constitution. So the HI branch requires the HI block to
# CO-OCCUR with at least one OTHER independent constitution signature -- the
# protected-files heading, the gate-commands line, OR an actual fenced-code
# reproduction context (a ``` fence, which a prose enumeration lacks). A real
# verbatim reproduction (appendix, fixture) carries one of those; a prose
# enumeration carries none.
_HI_TOKENS: tuple[str, ...] = ("HI-1:", "HI-2:", "HI-3:", "HI-4:", "HI-5:", "HI-6:")

# The MISSION.md section heading that introduces the hard-invariant block. Used
# to corroborate the structured-HI signature: a full line-leading HI-1..HI-6
# block UNDER this heading is a verbatim MISSION reproduction (calc's MISSION.md
# carries exactly this heading + block); a casual definition-list of the six
# invariants elsewhere, lacking the heading, is NOT flagged on structure alone.
_HARD_INVARIANTS_HEADING_RE = re.compile(r"(?im)^#{1,6}\s+hard invariants\b")

# A fenced code block (```), the markdown reproduction-context signal. One of
# the independent corroborating signatures for the HI branch.
_FENCED_CODE_MARKER = "```"


def _hi_block_is_line_leading(text: str) -> bool:
    """True iff ALL of HI-1:..HI-6: appear as LINE-LEADING items.

    A verbatim MISSION.md reproduction lists each hard invariant as its own
    line item -- ``- HI-N: ...`` (bulleted) or ``HI-N: ...`` at line start. A
    doc that merely MENTIONS the invariants inline in prose ("...covers HI-1:
    foo and HI-2: bar...") has them mid-line, so this returns False and the
    prose enumeration is not flagged. Each of the six tokens must match.
    """
    return all(
        re.search(rf"(?m)^[ \t]*(?:[-*]\s+)?{re.escape(tok)}", text) is not None
        for tok in _HI_TOKENS
    )


def _is_verbatim_constitution(text: str) -> str | None:
    """Return the signature name if ``text`` reproduces the calc constitution.

    Tuned so plain concept-mentions (no protected-files heading, no full HI
    block) do NOT trip it, AND so a doc that merely ENUMERATES HI-1..HI-6 in
    PROSE (invariants inline in sentences) does NOT trip it. Returns None when
    no signature matches. The gate's OWN machinery (which necessarily carries
    these signature strings as detection patterns / planted fixtures) is
    exempted upstream by :data:`_SELF_MACHINERY`, so this does not special-case
    it.
    """
    if _SIG_PROTECTED_FILES in text and _SIG_GATE_COMMANDS in text:
        return "protected-files + gate-commands"
    # The verbatim gate-commands heading ("## Gate commands (validator runs
    # verbatim, in order, in fresh worktree)") is the CLAUDE.md constitution's
    # distinctive line and is a reproduction signature on its own. (A sample
    # target fixture should use the minimal "## Gate commands" heading the
    # validator actually parses -- the full parenthetical phrasing appears only
    # in a real reproduction. NOTE: a Step-16 narrowing that dropped this branch
    # was REVERTED -- it let the verbatim calc CLAUDE.md fixture ship unflagged;
    # the fixtures were sanitized instead. See dev/.claude/rules/code-quality.md
    # "audit wire shape" -- do not relax the detector to match a leak.)
    if _SIG_GATE_COMMANDS in text:
        return "gate-commands line"
    # A full HI-1..HI-6 block whose tokens are LINE-LEADING bullets UNDER a
    # "## Hard invariants" heading is the structure of a verbatim MISSION.md
    # reproduction (calc's MISSION.md carries exactly that heading + block). The
    # heading corroboration keeps a casual definition-list of the six invariants
    # (no MISSION heading) from false-positiving while still catching a real
    # MISSION reproduction. Prose enumerations (tokens mid-line) are already
    # excluded by _hi_block_is_line_leading. NOTE: a doc that DOES place a full
    # HI-1..HI-6 bullet block under a "## Hard invariants" heading WILL be
    # flagged by design (fail-safe) -- if that is a legitimate factory doc,
    # manifest-exclude it or reword the heading rather than relaxing this branch.
    if _hi_block_is_line_leading(text) and _HARD_INVARIANTS_HEADING_RE.search(text):
        return "full HI-1..HI-6 block (structured)"
    # Weaker fallback: the full HI block (in any layout) co-occurring with an
    # independent signature -- e.g. a fenced reproduction context.
    if all(tok in text for tok in _HI_TOKENS):
        if _SIG_PROTECTED_FILES in text or _FENCED_CODE_MARKER in text:
            return "full HI-1..HI-6 block"
    return None


# --- snapshot enumeration ------------------------------------------------


def _iter_snapshot_files(snapshot_dir: Path) -> list[str]:
    """Return snapshot-relative POSIX paths of all files (excluding .git/)."""
    rels: list[str] = []
    for p in sorted(snapshot_dir.rglob("*")):
        if not p.is_file():
            continue
        rel = p.relative_to(snapshot_dir).as_posix()
        if rel == ".git" or rel.startswith(".git/"):
            continue
        rels.append(rel)
    return rels


def _read_text(snapshot_dir: Path, rel: str) -> str | None:
    """Read a snapshot file as utf-8 text, or None if binary/undecodable."""
    if PurePosixPath(rel).suffix.lower() in _BINARY_SUFFIXES:
        return None
    try:
        return (snapshot_dir / rel).read_text(encoding="utf-8")
    except (UnicodeDecodeError, OSError):
        return None


def _is_shipped_skill_or_doc(rel: str) -> bool:
    """True if ``rel`` is a shipped skill file or doc (class 6 scope)."""
    if rel.startswith(".claude/skills/"):
        return True
    if rel.startswith("documentation/") or rel.startswith("docs/"):
        return True
    return PurePosixPath(rel).suffix.lower() == ".md"


# --- assertion classes ---------------------------------------------------


def check_secret_patterns(snapshot_dir: Path, rels: Iterable[str]) -> list[Finding]:
    """Class 1: no secret-shaped literals in any text file.

    The gate's own machinery (:data:`_SELF_MACHINERY`) is exempt: it carries the
    secret SHAPES it detects + planted fake tokens in its tests, never a real leak.
    """
    findings: list[Finding] = []
    for rel in rels:
        if rel in _SELF_MACHINERY:
            continue
        text = _read_text(snapshot_dir, rel)
        if text is None:
            continue
        findings.extend(_scan_secret_patterns(rel, text))
    return findings


def _is_legitimate_stub(snapshot_dir: Path, rel: str, mode: str) -> bool:
    """True if ``rel`` is an EXPECTED stub occupying an excluded prompt path.

    In factory mode the builder excludes the REAL prompt bytes (the manifest's
    ``harness/*/prompts/*.md`` etc.) but RE-CREATES a marker-bearing stub at
    the same path. Such a stub is not a leak -- it is the builder's intended
    output. A path is a legitimate stub iff (a) the mode is factory, (b) the
    path matches a factory prompt-exclusion glob, AND (c) the file carries
    :data:`STUB_PROMPT_MARKER` (proving it is a stub, not a copied real prompt).
    """
    if mode != "factory":
        return False
    if not any(_fnmatch.fnmatch(rel, g) for g in FACTORY_STUB_PROMPT_GLOBS):
        return False
    text = _read_text(snapshot_dir, rel)
    return text is not None and STUB_PROMPT_MARKER in text


def check_excluded_paths_absent(
    snapshot_dir: Path, rels: Iterable[str], patterns: list[str], mode: str
) -> list[Finding]:
    """Class 2: no shipped file matches an in-scope exclude pattern.

    Exemption: a factory prompt path whose file is a marker-bearing STUB is
    the builder's intended output (the real bytes were excluded; the stub
    re-occupies the path so the loader still functions). It is NOT a leak.
    """
    findings: list[Finding] = []
    for rel in rels:
        if not path_excluded(rel, patterns):
            continue
        if _is_legitimate_stub(snapshot_dir, rel, mode):
            continue
        findings.append(
            Finding(
                cls="excluded-path-present",
                path=rel,
                detail="file matches an in-scope exclude pattern but survived in the snapshot",
            )
        )
    return findings


def check_constitution_absent(rels: Iterable[str]) -> list[Finding]:
    """Class 3 (calc): the three constitution docs must be absent."""
    findings: list[Finding] = []
    for rel in rels:
        if PurePosixPath(rel).name in _CONSTITUTION_DOCS:
            findings.append(
                Finding(
                    cls="constitution-present",
                    path=rel,
                    detail="calc constitution doc must not appear in a calc snapshot",
                )
            )
    return findings


def check_constitution_refs(
    snapshot_dir: Path,
    rels: Iterable[str],
    present: frozenset[str],
) -> tuple[list[Finding], set[tuple[str, str]]]:
    """Class 4 (calc): no shipped file may link to an omitted constitution doc.

    Existence-based (the same filesystem TRUTH class 8 uses): a link is
    flagged iff it resolves to a constitution basename AND that resolved
    target is ABSENT from the snapshot (``present``). A calc snapshot omits
    the constitution docs, so a link to one resolves to an absent file.

    Returns ``(findings, reported)`` where ``reported`` is the set of
    ``(referrer_rel, resolved_target)`` pairs this check flagged. Class 8
    consumes ``reported`` to DEDUPE -- a dangling constitution link is a
    subset of "dangling link to an absent path", so #8 skips any pair #4
    already reported (the constitution message is the more specific one).
    """
    findings: list[Finding] = []
    reported: set[tuple[str, str]] = set()
    for rel in rels:
        text = _read_text(snapshot_dir, rel)
        if text is None:
            continue
        for target in _link_targets(rel, text):
            resolved = _normalize_link_target(rel, target)
            if resolved is None:
                continue
            if PurePosixPath(resolved).name not in _CONSTITUTION_DOCS:
                continue
            if resolved in present:
                # The constitution doc is actually present (not omitted) --
                # not a dangling ref. (Class 3 flags an unexpectedly-present
                # constitution doc separately.)
                continue
            reported.add((rel, resolved))
            findings.append(
                Finding(
                    cls="dangling-constitution-ref",
                    path=rel,
                    detail=f"links to omitted constitution doc: {target!r}",
                )
            )
    return findings, reported


def check_ci_no_inline_secrets(snapshot_dir: Path) -> list[Finding]:
    """Class 5: .github/workflows/ci.yml may use only ${{ secrets.* }}."""
    rel = ".github/workflows/ci.yml"
    ci = snapshot_dir / rel
    if not ci.is_file():
        return []
    try:
        text = ci.read_text(encoding="utf-8")
    except (UnicodeDecodeError, OSError):
        return []
    findings: list[Finding] = []
    for lineno, line in enumerate(text.splitlines(), start=1):
        for label, pattern in _SECRET_PATTERNS:
            for match in pattern.finditer(line):
                if _match_is_placeholder(match, line, label):
                    continue
                findings.append(
                    Finding(
                        cls="ci-inline-secret",
                        path=rel,
                        detail=(
                            f"line {lineno}: {label} inline literal "
                            f"(use ${{{{ secrets.* }}}} instead): {match.group(0)!r}"
                        ),
                    )
                )
    return findings


def check_cross_project_refs(
    snapshot_dir: Path, rels: Iterable[str], names: Iterable[str]
) -> list[Finding]:
    """Class 6: shipped skills + docs must not name OTHER private projects.

    ``names`` is the operator-local denylist (see :func:`load_cross_project_names`).
    When empty (a public clone with no config), this is a no-op.
    """
    compiled = [(name, re.compile(rf"\b{re.escape(name)}\b", re.IGNORECASE)) for name in names]
    if not compiled:
        return []
    findings: list[Finding] = []
    for rel in rels:
        if not _is_shipped_skill_or_doc(rel):
            continue
        text = _read_text(snapshot_dir, rel)
        if text is None:
            continue
        for lineno, line in enumerate(text.splitlines(), start=1):
            for name, pattern in compiled:
                if pattern.search(line):
                    findings.append(
                        Finding(
                            cls="cross-project-ref",
                            path=rel,
                            detail=f"line {lineno}: names other private project {name!r}",
                        )
                    )
    return findings


def check_verbatim_constitution(snapshot_dir: Path, rels: Iterable[str]) -> list[Finding]:
    """Class 7 (factory): flag files reproducing the calc constitution verbatim.

    The gate's own machinery (:data:`_SELF_MACHINERY`) is exempt: it carries the
    constitution SIGNATURE strings it detects (and the gate's test plants sample
    governance blocks), never a real reproduction to be published.
    """
    findings: list[Finding] = []
    for rel in rels:
        if rel in _SELF_MACHINERY:
            continue
        text = _read_text(snapshot_dir, rel)
        if text is None:
            continue
        sig = _is_verbatim_constitution(text)
        if sig is not None:
            findings.append(
                Finding(
                    cls="verbatim-constitution",
                    path=rel,
                    detail=(
                        f"reproduces the calc constitution verbatim (signature: {sig}); "
                        "exclude or sanitize before publishing (Step 16)"
                    ),
                )
            )
    return findings


def check_dangling_excluded_links(
    snapshot_dir: Path,
    rels: Iterable[str],
    present: frozenset[str],
    already_reported: set[tuple[str, str]],
    patterns: list[str],
) -> list[Finding]:
    """Class 8: a relative/markdown link whose target is ABSENT is dangling.

    Filesystem TRUTH, not pattern-matching: a link in a shipped DOC file is
    flagged iff its resolved target is ABSENT from the built snapshot tree --
    as either a file (``present``) OR a directory (``(snapshot_dir/resolved)``
    exists on disk). Crucially this means:

      * A link to a manifest-excluded prompt path that the builder RE-STUBS
        (the stub file EXISTS at that path) is NOT flagged -- the target is
        present. (This is the bug the existence reframe fixes: pattern-based
        matching false-failed a correctly-built factory snapshot whose docs
        link a re-stubbed prompt, e.g. master_plan.md -> critic.md.)
      * A link to an EXISTING DIRECTORY (``[archive/](archive/)``,
        ``[../../harness/](../../harness/)``) is NOT flagged: the directory
        exists in the snapshot even though it is not a file in ``present``.
      * A link to a genuinely-omitted file (an excluded appendix, or -- in a
        calc snapshot -- an omitted constitution doc) IS flagged: the target
        is absent.

    Only DOC files are scanned and code blocks / non-path-shaped targets are
    rejected (:func:`_link_targets`), so a ``](`` inside a ``.py`` source file
    or an example code block in a markdown file is not extracted as a link.
    External links (http(s)://, mailto:, protocol-relative //) and pure
    same-page ``#anchor`` links are skipped by :func:`_normalize_link_target`.

    Dedupe: ``already_reported`` holds the ``(referrer, resolved)`` pairs that
    the constitution-specific class 4 already flagged; #8 skips them so a
    single dangling link is reported exactly once (with #4's more specific
    constitution message).
    """
    findings: list[Finding] = []
    for rel in rels:
        text = _read_text(snapshot_dir, rel)
        if text is None:
            continue
        for target in _link_targets(rel, text):
            resolved = _normalize_link_target(rel, target)
            if resolved is None:
                continue
            if resolved in present:
                continue  # target exists as a FILE in the snapshot -- not dangling.
            # A link to an EXISTING DIRECTORY (e.g. ``archive/``, ``../../harness/``)
            # resolves to a non-file, so it is NOT in ``present`` (a file-only set)
            # -- but it is a valid target, not dangling. Existence on disk (file OR
            # directory) is the truth; ``present`` is the fast file path.
            if (snapshot_dir / resolved).exists():
                continue
            if (rel, resolved) in already_reported:
                continue  # class 4 already reported this exact dangling link.
            # INTENTIONAL OMISSION, not rot: a link whose resolved target lies
            # under a manifest DIRECTORY-PREFIX exclude points at a whole tree
            # the operator DELIBERATELY curated out of the public export (e.g.
            # documentation/archive/, documentation/ideas/). The manifest is the
            # documented record of that choice, so such a reference is expected.
            # Only directory-prefix excludes are honored here (not bare basename
            # globs like "plan.md") so a genuinely-broken link whose basename
            # merely collides with an exclude glob is STILL reported as rot.
            if _under_excluded_dir(resolved, patterns):
                continue
            findings.append(
                Finding(
                    cls="dangling-excluded-link",
                    path=rel,
                    detail=(
                        f"links to {resolved!r} (via {target!r}); that target is "
                        "absent from the snapshot (dangling link)"
                    ),
                )
            )
    return findings


# --- orchestration -------------------------------------------------------


def _resolve_manifest(snapshot_dir: Path, manifest_arg: str | None) -> Path:
    """Pick the manifest: --manifest, else snapshot-local, else repo-root.

    Raises FileNotFoundError if none exists.
    """
    if manifest_arg is not None:
        path = Path(manifest_arg)
        if not path.is_file():
            raise FileNotFoundError(f"--manifest not found: {path}")
        return path
    local = snapshot_dir / "snapshot-exclude.manifest"
    if local.is_file():
        return local
    repo_root_manifest = Path(__file__).resolve().parent.parent / "snapshot-exclude.manifest"
    if repo_root_manifest.is_file():
        return repo_root_manifest
    raise FileNotFoundError(
        "no manifest found: pass --manifest, or place snapshot-exclude.manifest "
        f"in the snapshot dir ({local}) or repo root ({repo_root_manifest})"
    )


def verify_snapshot(
    *,
    mode: str,
    snapshot_dir: Path,
    manifest_path: Path,
    cross_project_names: Iterable[str] = (),
) -> list[Finding]:
    """Run every assertion class over the snapshot. Returns ALL findings.

    Mode-gated: classes 3, 4 apply to ``calc`` only; class 7 applies to
    ``factory`` only. Classes 1, 2, 5, 6, 8 apply to both. Class 8 (dangling
    links) is existence-based (target absent from the snapshot) and dedupes
    against the constitution-specific class 4 so a single dangling link is
    reported exactly once. ``cross_project_names`` is the operator-local class-6
    denylist (empty by default -> class 6 is a no-op; see
    :func:`load_cross_project_names`).
    """
    patterns = load_manifest(manifest_path, mode=mode)
    rels = _iter_snapshot_files(snapshot_dir)
    # The set of files actually PRESENT in the built snapshot tree. Classes 4
    # and 8 use this as filesystem TRUTH: a link is dangling iff its resolved
    # target is NOT in this set (a re-stubbed prompt path IS in it; a
    # genuinely-omitted target is not).
    present = frozenset(rels)

    findings: list[Finding] = []
    # Class 1 -- secret patterns (both modes).
    findings.extend(check_secret_patterns(snapshot_dir, rels))
    # Class 2 -- manifest-excluded paths absent (both modes).
    findings.extend(check_excluded_paths_absent(snapshot_dir, rels, patterns, mode))
    # Class 3 / 4 -- calc only. Class 4 returns the (referrer, target) pairs it
    # reported so class 8 can DEDUPE (a dangling constitution link is a subset
    # of "dangling link"; report it once with #4's specific message).
    dangling_already_reported: set[tuple[str, str]] = set()
    if mode == "calc":
        findings.extend(check_constitution_absent(rels))
        const_findings, dangling_already_reported = check_constitution_refs(
            snapshot_dir, rels, present
        )
        findings.extend(const_findings)
    # Class 5 -- ci.yml inline secrets (both modes).
    findings.extend(check_ci_no_inline_secrets(snapshot_dir))
    # Class 6 -- cross-project references (both modes). Names are operator-local
    # config (empty -> no-op); see load_cross_project_names.
    findings.extend(check_cross_project_refs(snapshot_dir, rels, cross_project_names))
    # Class 7 -- verbatim calc-constitution in the factory snapshot.
    if mode == "factory":
        findings.extend(check_verbatim_constitution(snapshot_dir, rels))
    # Class 8 -- dangling links: target ABSENT from the snapshot (both modes),
    # deduped against the constitution-specific class 4. A link whose target
    # matches a manifest exclude pattern is an INTENTIONAL omission (curated
    # out), not rot, so ``patterns`` is threaded in to skip those.
    findings.extend(
        check_dangling_excluded_links(
            snapshot_dir, rels, present, dangling_already_reported, patterns
        )
    )

    return findings


def _parse_args(argv: list[str] | None) -> argparse.Namespace:
    p = argparse.ArgumentParser(
        prog="verify-public-snapshot",
        description="Fail-loud verification gate over a built public snapshot.",
    )
    p.add_argument(
        "--type",
        dest="mode",
        required=True,
        choices=("factory", "calc"),
        help="Which snapshot shape is being verified.",
    )
    p.add_argument(
        "snapshot_dir",
        nargs="?",
        default=None,
        help="The built snapshot directory to audit (positional).",
    )
    p.add_argument(
        "--snapshot",
        dest="snapshot_opt",
        default=None,
        help="The built snapshot directory to audit (alternative to positional).",
    )
    p.add_argument(
        "--manifest",
        default=None,
        help=(
            "Exclude manifest path (default: <snapshot>/snapshot-exclude.manifest "
            "if present, else the repo-root manifest)."
        ),
    )
    p.add_argument(
        "--cross-project-names",
        default=None,
        help=(
            "Class-6 denylist config: a file of private project names, one per line "
            "(default: <repo-root>/snapshot-cross-project-names.txt if present, else "
            "class 6 is inactive). Operator-local; excluded from the public snapshot."
        ),
    )
    return p.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    """CLI entry point. Returns 0 (clean) or 1 (findings)."""
    args = _parse_args(argv)
    snapshot_value = args.snapshot_dir or args.snapshot_opt
    if not snapshot_value:
        print(
            "error: snapshot directory is required (positional or --snapshot)",
            file=sys.stderr,
        )
        return 2
    snapshot_dir = Path(snapshot_value)
    if not snapshot_dir.is_dir():
        print(f"error: snapshot directory not found: {snapshot_dir}", file=sys.stderr)
        return 2

    try:
        manifest_path = _resolve_manifest(snapshot_dir, args.manifest)
    except FileNotFoundError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2

    # Class-6 denylist: operator-local config (excluded from the snapshot). When
    # absent (a public clone), class 6 is inactive -- announce it so the omission
    # is never silent.
    cross_project_config = _resolve_cross_project_config(args.cross_project_names)
    cross_project_names = load_cross_project_names(cross_project_config)
    if not cross_project_names:
        print(
            f"note: no cross-project-names config found "
            f"(looked for {_CROSS_PROJECT_CONFIG_NAME}); "
            "class 6 (cross-project reference scan) is INACTIVE for this run.",
            file=sys.stderr,
        )

    try:
        findings = verify_snapshot(
            mode=args.mode,
            snapshot_dir=snapshot_dir,
            manifest_path=manifest_path,
            cross_project_names=cross_project_names,
        )
    except Exception as exc:  # noqa: BLE001 -- fail loud, surface any auditor error
        print(f"error: verification aborted: {exc}", file=sys.stderr)
        return 2

    if not findings:
        print(
            f"OK: {args.mode} snapshot at {snapshot_dir.resolve()} is clean "
            f"(0 findings; manifest {manifest_path})"
        )
        return 0

    print(
        f"FAIL: {len(findings)} finding(s) in {args.mode} snapshot at "
        f"{snapshot_dir.resolve()} (manifest {manifest_path}):",
        file=sys.stderr,
    )
    for finding in findings:
        print(f"  {finding.render()}", file=sys.stderr)
    return 1


if __name__ == "__main__":  # pragma: no cover -- exercised via tests
    sys.exit(main())
