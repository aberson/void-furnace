"""Tests for scripts/verify-public-snapshot.py (Phase OSS Step 6 / OSS6).

The verification gate audits a BUILT public snapshot and exits non-zero on
any leak. These tests:

  - build a CLEAN fixture snapshot WITH THE BUILDER (producer -> consumer
    round trip) and assert the gate exits 0; and
  - hand-construct a snapshot directory with a PLANTED violation of EACH
    assertion class (1-8) and assert the gate exits non-zero and the finding
    names the right class + file.

Both scripts are dash-named, so we importlib-load them by path -- mirroring
``tests/test_build_public_snapshot.py``. Everything happens in ``tmp_path``;
never the real repo.

SECURITY NOTE: this file and ``scripts/verify-public-snapshot.py`` are listed
in the gate's ``_SELF_MACHINERY`` set and are therefore EXEMPT from the secret
(class 1) and verbatim-constitution (class 7) scans -- they necessarily carry
the secret SHAPES and constitution SIGNATURE strings the gate detects, plus the
fake ``ghp_``/``sk-ant-`` tokens planted below as test data. Consequence: a REAL
secret committed into either file would NOT be caught by the gate. Keep planted
credentials in this file obviously fake; never paste a real token here.
"""

from __future__ import annotations

import importlib.util
import subprocess
import sys
from pathlib import Path
from types import ModuleType

_REPO_ROOT = Path(__file__).resolve().parents[1]
_VERIFY_SCRIPT = _REPO_ROOT / "scripts" / "verify-public-snapshot.py"
_BUILD_SCRIPT = _REPO_ROOT / "scripts" / "build-public-snapshot.py"


def _load_module(name: str, path: Path) -> ModuleType:
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    # Register BEFORE exec so @dataclass (which looks up cls.__module__ in
    # sys.modules during class creation) resolves the still-executing module.
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


_VERIFY = _load_module("verify_public_snapshot", _VERIFY_SCRIPT)
_BUILD = _load_module("build_public_snapshot", _BUILD_SCRIPT)


# --------------------------------------------------------------------- #
# helpers
# --------------------------------------------------------------------- #


def _write(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")


def _git(args: list[str], cwd: Path) -> str:
    proc = subprocess.run(
        ["git", "-c", "user.name=Fixture", "-c", "user.email=fixture@test.invalid", *args],
        cwd=str(cwd),
        check=True,
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    return proc.stdout


def _classes(findings: list[object]) -> set[str]:
    return {f.cls for f in findings}  # type: ignore[attr-defined]


# A minimal fixture manifest mirroring the real one's shape.
_FIXTURE_MANIFEST = (
    "# fixture manifest\n"
    "[factory] harness/*/prompts/*.md\n"
    "[factory] src/void_furnace/prompts/*.md\n"
    ".plan-expedite-state*\n"
    "runs/\n"
    "[calc] MISSION.md\n"
    "[calc] FACTORY_RULES.md\n"
    "[calc] CLAUDE.md\n"
)


def _clean_source_repo(tmp_path: Path) -> Path:
    """A tiny tracked git repo whose factory snapshot is CLEAN.

    Deliberately carries placeholder-looking secret strings so the secret
    scanner's placeholder allowlist is exercised (it must NOT flag them).
    """
    src = tmp_path / "clean_src"
    src.mkdir()
    _git(["init", "-q"], cwd=src)

    _write(src / "README.md", "# Clean fixture project\n\nSee [docs](documentation/guide.md).\n")
    _write(src / "documentation" / "guide.md", "# Guide\n\nNothing secret here.\n")
    _write(src / "src" / "void_furnace" / "main.py", "def main() -> int:\n    return 0\n")
    # Real prompt content -> the builder stubs it, so the stub (not the real
    # bytes) ships. Stubs carry no secrets.
    _write(src / "harness" / "v1" / "prompts" / "coder.md", "REAL-CODER do not ship\n")
    _write(src / "src" / "void_furnace" / "prompts" / "critic.md", "REAL-CRITIC do not ship\n")
    # Operator state -> excluded.
    _write(src / ".plan-expedite-state", "phase=OSS\n")
    # A docs file with PLACEHOLDER credentials -- must PASS (no false positive).
    _write(
        src / "documentation" / "auth.md",
        (
            "# Auth\n\n"
            "Set your token:\n\n"
            "    CLAUDE_CODE_OAUTH_TOKEN=<your-token-here>\n"
            "    export ANTHROPIC_API_KEY=sk-ant-...\n"
            "    GITHUB_TOKEN=ghp_xxxxxxxxxxxxxxxxxxxxxxxx\n"
            '    api_key = "your-api-key-should-be-ignored"\n'
        ),
    )
    # A ci.yml that uses only ${{ secrets.* }} -- must PASS.
    _write(
        src / ".github" / "workflows" / "ci.yml",
        (
            "name: ci\n"
            "on: [push]\n"
            "jobs:\n"
            "  test:\n"
            "    runs-on: ubuntu-latest\n"
            "    env:\n"
            "      TOKEN: ${{ secrets.GH_TOKEN }}\n"
            "    steps:\n"
            "      - run: echo ok\n"
        ),
    )

    _write(src / "snapshot-exclude.manifest", _FIXTURE_MANIFEST)
    _git(["add", "-A"], cwd=src)
    _git(["commit", "-q", "-m", "clean fixture"], cwd=src)
    return src


def _build_clean_factory_snapshot(tmp_path: Path) -> Path:
    src = _clean_source_repo(tmp_path)
    out = tmp_path / "clean_factory_snap"
    rc = _BUILD.main(["--type", "factory", "--src", str(src), "--out", str(out)])
    assert rc == 0
    return out


def _build_clean_calc_snapshot(tmp_path: Path) -> Path:
    """Build a calc snapshot whose source has the constitution + a README that
    links it; calc mode omits the docs and (here) the README does not link them
    so it stays clean. Hand-built source (calc has no factory prompts)."""
    src = tmp_path / "clean_calc_src"
    src.mkdir()
    _git(["init", "-q"], cwd=src)
    _write(src / "MISSION.md", "secret mission\n")
    _write(src / "FACTORY_RULES.md", "secret rules\n")
    _write(src / "CLAUDE.md", "secret claude\n")
    _write(src / "src" / "calc.py", "def add(a: int, b: int) -> int:\n    return a + b\n")
    # README that does NOT reference the omitted docs (the Step-5 rewritten shape).
    _write(src / "README.md", "# calc\n\nA small calculator. See [src](src/calc.py).\n")
    _write(
        src / "snapshot-exclude.manifest",
        "[calc] MISSION.md\n[calc] FACTORY_RULES.md\n[calc] CLAUDE.md\n",
    )
    _git(["add", "-A"], cwd=src)
    _git(["commit", "-q", "-m", "clean calc fixture"], cwd=src)
    out = tmp_path / "clean_calc_snap"
    assert _BUILD.main(["--type", "calc", "--src", str(src), "--out", str(out)]) == 0
    return out


def _bare_snapshot(tmp_path: Path, name: str, manifest: str = _FIXTURE_MANIFEST) -> Path:
    """A hand-built (non-git) snapshot dir with the fixture manifest in it."""
    snap = tmp_path / name
    snap.mkdir()
    _write(snap / "snapshot-exclude.manifest", manifest)
    return snap


# --------------------------------------------------------------------- #
# CLEAN snapshots -> exit 0
# --------------------------------------------------------------------- #


def test_clean_factory_snapshot_passes(tmp_path: Path) -> None:
    out = _build_clean_factory_snapshot(tmp_path)
    rc = _VERIFY.main(["--type", "factory", str(out)])
    assert rc == 0, "clean factory snapshot must verify clean (placeholders not flagged)"


def test_clean_calc_snapshot_passes(tmp_path: Path) -> None:
    out = _build_clean_calc_snapshot(tmp_path)
    rc = _VERIFY.main(["--type", "calc", str(out)])
    assert rc == 0


def test_clean_factory_snapshot_no_findings_via_api(tmp_path: Path) -> None:
    """Belt-and-suspenders: the function-level API also reports zero findings."""
    out = _build_clean_factory_snapshot(tmp_path)
    findings = _VERIFY.verify_snapshot(
        mode="factory",
        snapshot_dir=out,
        manifest_path=out / "snapshot-exclude.manifest",
    )
    assert findings == [], f"expected no findings, got: {[f.render() for f in findings]}"


# --------------------------------------------------------------------- #
# Class 1: secret patterns
# --------------------------------------------------------------------- #


def test_class1_planted_secret_fails(tmp_path: Path) -> None:
    snap = _bare_snapshot(tmp_path, "snap_secret")
    # A REAL-shaped GitHub PAT + an Anthropic key + an OAuth assignment.
    _write(
        snap / "src" / "leak.py",
        (
            'GITHUB_TOKEN = "ghp_A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6Q7r8"\n'
            'KEY = "sk-ant-api03-Zz9Yy8Xx7Ww6Vv5Uu4Tt3Ss2Rr1Qq0Pp9"\n'
            "CLAUDE_CODE_OAUTH_TOKEN=sk-ant-oat01-realrealrealrealrealreal\n"
        ),
    )
    findings = _VERIFY.verify_snapshot(
        mode="factory", snapshot_dir=snap, manifest_path=snap / "snapshot-exclude.manifest"
    )
    assert "secret-pattern" in _classes(findings)
    assert any(f.path == "src/leak.py" for f in findings)
    assert _VERIFY.main(["--type", "factory", str(snap)]) == 1


def test_class1_code_expression_not_flagged(tmp_path: Path) -> None:
    """An UNQUOTED Python attribute/call RHS (``api_key = self._resolve_api_key()``,
    ``token = verdict_match.group(1)``) is code, not a secret literal -- must
    NOT trip class 1. A QUOTED secret-shaped literal is still flagged."""
    snap = _bare_snapshot(tmp_path, "snap_code_expr")
    _write(
        snap / "src" / "models.py",
        (
            "def f(self):\n"
            "    api_key = self._resolve_api_key()\n"
            "    token = verdict_match.group(1).strip().upper()\n"
            "    secret = some_module.lookup_value\n"
        ),
    )
    findings = _VERIFY.verify_snapshot(
        mode="factory", snapshot_dir=snap, manifest_path=snap / "snapshot-exclude.manifest"
    )
    assert "secret-pattern" not in _classes(findings)


def test_class1_placeholder_does_not_fail(tmp_path: Path) -> None:
    """Placeholder credentials alone must NOT trip class 1 (no false positive)."""
    snap = _bare_snapshot(tmp_path, "snap_placeholder")
    _write(
        snap / "docs.md",
        (
            "CLAUDE_CODE_OAUTH_TOKEN=<your-token>\n"
            'api_key = "your-api-key-should-be-ignored"\n'
            "token: sk-ant-...\n"
            "GH=ghp_xxxxxxxxxxxxxxxxxxxxxxxxxx\n"
        ),
    )
    findings = _VERIFY.verify_snapshot(
        mode="factory", snapshot_dir=snap, manifest_path=snap / "snapshot-exclude.manifest"
    )
    assert "secret-pattern" not in _classes(findings)


# --------------------------------------------------------------------- #
# Class 2: manifest-excluded path present
# --------------------------------------------------------------------- #


def test_class2_excluded_path_present_fails(tmp_path: Path) -> None:
    snap = _bare_snapshot(tmp_path, "snap_excluded")
    # A file the manifest excludes (operator state) survived in the snapshot.
    _write(snap / ".plan-expedite-state", "phase=OSS\n")
    # And a runs/ file (directory-prefix exclusion).
    _write(snap / "runs" / "a" / "log.txt", "telemetry\n")
    findings = _VERIFY.verify_snapshot(
        mode="factory", snapshot_dir=snap, manifest_path=snap / "snapshot-exclude.manifest"
    )
    assert "excluded-path-present" in _classes(findings)
    paths = {f.path for f in findings if f.cls == "excluded-path-present"}
    assert ".plan-expedite-state" in paths
    assert "runs/a/log.txt" in paths
    assert _VERIFY.main(["--type", "factory", str(snap)]) == 1


def test_class2_stub_prompt_path_exempt(tmp_path: Path) -> None:
    """A marker-bearing STUB at a prompt path is the builder's intended output,
    NOT a leak -- class 2 must exempt it."""
    snap = _bare_snapshot(tmp_path, "snap_stub_ok")
    _write(
        snap / "harness" / "v1" / "prompts" / "coder.md",
        f"{_VERIFY.STUB_PROMPT_MARKER}\n\n# Coder (stub)\n\nplaceholder\n",
    )
    findings = _VERIFY.verify_snapshot(
        mode="factory", snapshot_dir=snap, manifest_path=snap / "snapshot-exclude.manifest"
    )
    assert "excluded-path-present" not in _classes(findings)


def test_class2_real_prompt_leak_at_prompt_path_flagged(tmp_path: Path) -> None:
    """A REAL prompt (no stub marker) that leaked to an excluded prompt path
    must STILL be flagged -- the exemption is stub-only."""
    snap = _bare_snapshot(tmp_path, "snap_real_prompt_leak")
    _write(
        snap / "harness" / "v1" / "prompts" / "coder.md",
        "REAL CODER PROMPT do not publish\n",
    )
    findings = _VERIFY.verify_snapshot(
        mode="factory", snapshot_dir=snap, manifest_path=snap / "snapshot-exclude.manifest"
    )
    assert "excluded-path-present" in _classes(findings)
    assert any(f.path == "harness/v1/prompts/coder.md" for f in findings)


# --------------------------------------------------------------------- #
# Class 3: calc constitution present (calc)
# --------------------------------------------------------------------- #


def test_class3_constitution_present_in_calc_fails(tmp_path: Path) -> None:
    snap = _bare_snapshot(tmp_path, "snap_constitution")
    _write(snap / "MISSION.md", "the mission\n")
    _write(snap / "CLAUDE.md", "code style\n")
    findings = _VERIFY.verify_snapshot(
        mode="calc", snapshot_dir=snap, manifest_path=snap / "snapshot-exclude.manifest"
    )
    # NOTE: MISSION.md/CLAUDE.md are ALSO manifest-excluded, so class 2 fires
    # too; class 3 is the constitution-specific assertion we assert here.
    assert "constitution-present" in _classes(findings)
    assert {f.path for f in findings if f.cls == "constitution-present"} == {
        "MISSION.md",
        "CLAUDE.md",
    }
    assert _VERIFY.main(["--type", "calc", str(snap)]) == 1


# --------------------------------------------------------------------- #
# Class 4: dangling constitution ref (calc)
# --------------------------------------------------------------------- #


def test_class4_dangling_constitution_ref_in_calc_fails(tmp_path: Path) -> None:
    snap = _bare_snapshot(tmp_path, "snap_dangling_ref")
    # README links the omitted MISSION.md (the doc itself is absent -> dangling).
    _write(snap / "README.md", "Governed by [MISSION.md](MISSION.md).\n")
    findings = _VERIFY.verify_snapshot(
        mode="calc", snapshot_dir=snap, manifest_path=snap / "snapshot-exclude.manifest"
    )
    assert "dangling-constitution-ref" in _classes(findings)
    assert any(f.path == "README.md" for f in findings if f.cls == "dangling-constitution-ref")
    assert _VERIFY.main(["--type", "calc", str(snap)]) == 1


# --------------------------------------------------------------------- #
# Class 5: ci.yml inline secret
# --------------------------------------------------------------------- #


def test_class5_ci_inline_secret_fails(tmp_path: Path) -> None:
    snap = _bare_snapshot(tmp_path, "snap_ci")
    _write(
        snap / ".github" / "workflows" / "ci.yml",
        (
            "jobs:\n"
            "  test:\n"
            "    env:\n"
            "      TOKEN: ghp_A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6Q7r8\n"
            "    steps:\n"
            "      - run: echo ${{ secrets.OK }}\n"
        ),
    )
    findings = _VERIFY.verify_snapshot(
        mode="factory", snapshot_dir=snap, manifest_path=snap / "snapshot-exclude.manifest"
    )
    assert "ci-inline-secret" in _classes(findings)
    assert any(f.path == ".github/workflows/ci.yml" for f in findings)
    assert _VERIFY.main(["--type", "factory", str(snap)]) == 1


def test_class5_ci_secrets_reference_only_passes(tmp_path: Path) -> None:
    """A ci.yml referencing only ${{ secrets.* }} must NOT fail class 5."""
    snap = _bare_snapshot(tmp_path, "snap_ci_ok")
    _write(
        snap / ".github" / "workflows" / "ci.yml",
        (
            "jobs:\n  t:\n    env:\n      T: ${{ secrets.GH_TOKEN }}\n"
            "    steps:\n      - run: echo ok\n"
        ),
    )
    findings = _VERIFY.verify_snapshot(
        mode="factory", snapshot_dir=snap, manifest_path=snap / "snapshot-exclude.manifest"
    )
    assert "ci-inline-secret" not in _classes(findings)


# --------------------------------------------------------------------- #
# Class 6: cross-project reference
# --------------------------------------------------------------------- #


# Class-6 names are OPERATOR-LOCAL config (not hardcoded in the shipped gate);
# tests inject them explicitly so they do not depend on the ambient repo config.
_CROSS_PROJECT_NAMES = ("Alpha4Gate", "toybox", "sandtable")


def test_class6_cross_project_ref_fails(tmp_path: Path) -> None:
    snap = _bare_snapshot(tmp_path, "snap_cross")
    _write(
        snap / ".claude" / "skills" / "demo" / "SKILL.md",
        "This skill is shared with the toybox project and Alpha4Gate.\n",
    )
    _write(snap / "documentation" / "notes.md", "Like the sandtable workflow.\n")
    findings = _VERIFY.verify_snapshot(
        mode="factory",
        snapshot_dir=snap,
        manifest_path=snap / "snapshot-exclude.manifest",
        cross_project_names=_CROSS_PROJECT_NAMES,
    )
    assert "cross-project-ref" in _classes(findings)
    hit_paths = {f.path for f in findings if f.cls == "cross-project-ref"}
    assert ".claude/skills/demo/SKILL.md" in hit_paths
    assert "documentation/notes.md" in hit_paths
    # CLI path: names loaded from a config file via --cross-project-names.
    cfg = tmp_path / "names.txt"
    _write(cfg, "# private projects\nAlpha4Gate\ntoybox\nsandtable\n")
    assert _VERIFY.main(["--type", "factory", str(snap), "--cross-project-names", str(cfg)]) == 1


def test_class6_self_reference_does_not_fail(tmp_path: Path) -> None:
    """void_furnace / void_furnace_calc are SELF -> must not trip class 6."""
    snap = _bare_snapshot(tmp_path, "snap_self")
    _write(
        snap / "documentation" / "ok.md",
        "void_furnace builds void_furnace_calc. No other project named here.\n",
    )
    findings = _VERIFY.verify_snapshot(
        mode="factory",
        snapshot_dir=snap,
        manifest_path=snap / "snapshot-exclude.manifest",
        cross_project_names=_CROSS_PROJECT_NAMES,
    )
    assert "cross-project-ref" not in _classes(findings)


def test_class6_names_are_operator_local_config(tmp_path: Path) -> None:
    """Class-6 names load from an operator-local config file; with NO config the
    check is INACTIVE (a public clone), so a private-project mention is not
    flagged until the cloner supplies their own denylist. Guards the design that
    keeps the operator's private project portfolio out of the public snapshot."""
    snap = _bare_snapshot(tmp_path, "snap_cfg")
    _write(snap / "documentation" / "d.md", "References SomePrivateProj here.\n")
    # No names (the shipped/public default) -> class 6 inactive -> not flagged.
    findings_default = _VERIFY.verify_snapshot(
        mode="factory", snapshot_dir=snap, manifest_path=snap / "snapshot-exclude.manifest"
    )
    assert "cross-project-ref" not in _classes(findings_default)
    # Loader: parses names, skips blanks/comments, tolerates a missing file.
    cfg = tmp_path / "cfg.txt"
    _write(cfg, "# private projects\nSomePrivateProj\n\n# trailing comment\n")
    assert _VERIFY.load_cross_project_names(cfg) == ("SomePrivateProj",)
    assert _VERIFY.load_cross_project_names(tmp_path / "absent.txt") == ()
    # With the name configured, the mention IS flagged.
    findings_cfg = _VERIFY.verify_snapshot(
        mode="factory",
        snapshot_dir=snap,
        manifest_path=snap / "snapshot-exclude.manifest",
        cross_project_names=_VERIFY.load_cross_project_names(cfg),
    )
    assert "cross-project-ref" in _classes(findings_cfg)


# --------------------------------------------------------------------- #
# Class 7: verbatim calc-constitution in the FACTORY snapshot
# --------------------------------------------------------------------- #


def test_class7_verbatim_constitution_in_factory_fails(tmp_path: Path) -> None:
    snap = _bare_snapshot(tmp_path, "snap_verbatim")
    # A file reproducing the FACTORY_RULES + CLAUDE constitution verbatim
    # (both signature lines present).
    _write(
        snap / "documentation" / "appendix" / "A-constitution-templates.md",
        (
            "## Protected files (factory MUST NOT modify)\n"
            "- MISSION.md\n\n"
            "## Gate commands (validator runs verbatim, in order, in fresh worktree)\n"
            "1. uv sync\n"
        ),
    )
    findings = _VERIFY.verify_snapshot(
        mode="factory", snapshot_dir=snap, manifest_path=snap / "snapshot-exclude.manifest"
    )
    assert "verbatim-constitution" in _classes(findings)
    assert any(
        f.path == "documentation/appendix/A-constitution-templates.md"
        for f in findings
        if f.cls == "verbatim-constitution"
    )
    assert _VERIFY.main(["--type", "factory", str(snap)]) == 1


def test_class7_full_hi_block_in_reproduction_context_flagged(tmp_path: Path) -> None:
    """The full HI-1..HI-6 block in a real reproduction CONTEXT (a fenced-code
    block, the mission_md fixture shape) is verbatim -- the HI block co-occurs
    with an independent constitution signature, so #7 still fires."""
    snap = _bare_snapshot(tmp_path, "snap_hi")
    body = (
        "## Hard invariants\n\n```\n"
        + "".join(f"- HI-{n}: invariant text\n" for n in range(1, 7))
        + "```\n"
    )
    _write(snap / "tests" / "fixtures" / "mission_md.txt", body)
    findings = _VERIFY.verify_snapshot(
        mode="factory", snapshot_dir=snap, manifest_path=snap / "snapshot-exclude.manifest"
    )
    assert "verbatim-constitution" in _classes(findings)


def test_class7_hi_block_prose_enumeration_not_flagged(tmp_path: Path) -> None:
    """A doc that merely ENUMERATES HI-1..HI-6 in prose -- the full HI block but
    NO other constitution signature (no protected-files heading, no gate line,
    no fenced-code reproduction context) -- must NOT trip #7 (low-bug fix)."""
    snap = _bare_snapshot(tmp_path, "snap_hi_prose")
    body = (
        "# Design rationale\n\n"
        "The target's invariants are referenced throughout. "
        "HI-1: tests pass. HI-2: types check. HI-3: single surface. "
        "HI-4: cli entry. HI-5: identity helper. HI-6: lint clean. "
        "We discuss each below in prose.\n"
    )
    _write(snap / "documentation" / "rationale.md", body)
    findings = _VERIFY.verify_snapshot(
        mode="factory", snapshot_dir=snap, manifest_path=snap / "snapshot-exclude.manifest"
    )
    assert "verbatim-constitution" not in _classes(findings)


def test_class7_concept_mention_not_flagged(tmp_path: Path) -> None:
    """A plain concept-mention of the three-doc constitution must NOT trip #7."""
    snap = _bare_snapshot(tmp_path, "snap_concept")
    _write(
        snap / "documentation" / "wiki" / "factory.md",
        (
            "The target repo is governed by a three-doc constitution "
            "(MISSION, FACTORY_RULES, CLAUDE) that defines what to build "
            "and the quality gates. HI-1 is one of its hard invariants.\n"
        ),
    )
    findings = _VERIFY.verify_snapshot(
        mode="factory", snapshot_dir=snap, manifest_path=snap / "snapshot-exclude.manifest"
    )
    assert "verbatim-constitution" not in _classes(findings)


def test_class7_verbatim_gate_commands_heading_flagged(tmp_path: Path) -> None:
    """The verbatim gate-commands heading ("## Gate commands (validator runs
    verbatim, in order, in fresh worktree)") is the calc CLAUDE.md
    constitution's distinctive line and IS a class-7 signature on its own.

    REGRESSION GUARD (Step 16): a narrowing that dropped this branch was
    REVERTED -- it had let the verbatim calc CLAUDE.md fixture ship UNFLAGGED.
    The fix was to sanitize the fixtures, not relax the detector. The validator
    only needs the bare ``## Gate commands`` PREFIX to parse gates, so a
    sanitized sample fixture uses that minimal heading; the full parenthetical
    phrasing means a real reproduction."""
    # The verbatim heading IS flagged.
    snap = _bare_snapshot(tmp_path, "snap_gate_heading")
    _write(
        snap / "documentation" / "leaked.md",
        (
            "## Gate commands (validator runs verbatim, in order, in fresh worktree)\n"
            "1. `uv sync`\n2. `uv run pytest -q`\n"
        ),
    )
    findings = _VERIFY.verify_snapshot(
        mode="factory", snapshot_dir=snap, manifest_path=snap / "snapshot-exclude.manifest"
    )
    assert "verbatim-constitution" in _classes(findings)
    # The MINIMAL heading (what the validator actually parses) is NOT the
    # signature, so a sanitized sample fixture using it stays clean.
    snap2 = _bare_snapshot(tmp_path, "snap_gate_minimal")
    _write(
        snap2 / "tests" / "fixtures" / "claude_md.txt",
        "# Code style + gates\n\n## Gate commands\n1. `<install deps>`\n2. `<run tests>`\n",
    )
    findings2 = _VERIFY.verify_snapshot(
        mode="factory", snapshot_dir=snap2, manifest_path=snap2 / "snapshot-exclude.manifest"
    )
    assert "verbatim-constitution" not in _classes(findings2)


def test_class7_structured_hi_block_without_fence_flagged(tmp_path: Path) -> None:
    """STRENGTHENED (Step 16): a full HI-1..HI-6 block whose tokens are
    LINE-LEADING bullets IS a verbatim MISSION.md reproduction on its own -- no
    fenced-code / protected-files corroboration needed. Closes the gap where a
    verbatim MISSION.md (plain bulleted prose, no fence) slipped through #7."""
    snap = _bare_snapshot(tmp_path, "snap_struct_hi")
    body = "# Target — Mission\n\n## Hard invariants\n" + "".join(
        f"- HI-{n}: invariant {n} text.\n" for n in range(1, 7)
    )
    _write(snap / "tests" / "fixtures" / "mission_md.txt", body)
    findings = _VERIFY.verify_snapshot(
        mode="factory", snapshot_dir=snap, manifest_path=snap / "snapshot-exclude.manifest"
    )
    assert "verbatim-constitution" in _classes(findings)


def test_class7_structured_hi_list_without_mission_heading_not_flagged(tmp_path: Path) -> None:
    """FALSE-POSITIVE GUARD (Step 16): a casual definition-list of the six
    invariants that is NOT under a "## Hard invariants" MISSION heading must NOT
    trip #7 on structure alone. The structured-HI signature is corroborated by
    the MISSION section heading so a factory doc that merely summarizes the
    invariants in passing (no MISSION reproduction) stays clean."""
    snap = _bare_snapshot(tmp_path, "snap_struct_hi_noheading")
    body = "# Factory FAQ\n\n## What the target guarantees\n" + "".join(
        f"- HI-{n}: one-line summary {n}.\n" for n in range(1, 7)
    )
    _write(snap / "documentation" / "wiki" / "faq.md", body)
    findings = _VERIFY.verify_snapshot(
        mode="factory", snapshot_dir=snap, manifest_path=snap / "snapshot-exclude.manifest"
    )
    assert "verbatim-constitution" not in _classes(findings)


# --------------------------------------------------------------------- #
# Self-machinery exemption (Step 16 B1): the gate's own source + test
# carry detection-pattern strings + planted fixtures BY NECESSITY.
# --------------------------------------------------------------------- #


def test_self_machinery_exempt_from_secret_and_verbatim(tmp_path: Path) -> None:
    """The gate's OWN files (scripts/verify-public-snapshot.py + its test) carry
    secret SHAPES and constitution SIGNATURE strings as detection patterns /
    planted test data. They must NOT be flagged for class 1 or class 7."""
    snap = _bare_snapshot(tmp_path, "snap_self_machinery")
    payload = (
        'GITHUB_TOKEN = "ghp_A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6Q7r8"\n'
        "## Protected files (factory MUST NOT modify)\n"
        "## Gate commands (validator runs verbatim, in order, in fresh worktree)\n"
    )
    for rel in (
        "scripts/verify-public-snapshot.py",
        "tests/test_verify_public_snapshot.py",
    ):
        _write(snap / rel, payload)
    findings = _VERIFY.verify_snapshot(
        mode="factory", snapshot_dir=snap, manifest_path=snap / "snapshot-exclude.manifest"
    )
    assert "secret-pattern" not in _classes(findings)
    assert "verbatim-constitution" not in _classes(findings)


def test_self_machinery_exemption_is_path_scoped_not_content(tmp_path: Path) -> None:
    """The exemption is keyed on the machinery PATH, not the content: the SAME
    payload at a NON-machinery path IS still flagged. Guards against the
    exemption silently blinding the gate to a real leak elsewhere."""
    snap = _bare_snapshot(tmp_path, "snap_machinery_elsewhere")
    payload = (
        'GITHUB_TOKEN = "ghp_A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6Q7r8"\n'
        "## Protected files (factory MUST NOT modify)\n"
        "## Gate commands (validator runs verbatim, in order, in fresh worktree)\n"
    )
    _write(snap / "scripts" / "some_other_script.py", payload)
    findings = _VERIFY.verify_snapshot(
        mode="factory", snapshot_dir=snap, manifest_path=snap / "snapshot-exclude.manifest"
    )
    assert "secret-pattern" in _classes(findings)
    assert "verbatim-constitution" in _classes(findings)


def test_class7_not_checked_in_calc(tmp_path: Path) -> None:
    """Class 7 is factory-only; a verbatim file in a calc snapshot is not a #7."""
    snap = _bare_snapshot(tmp_path, "snap_verbatim_calc")
    _write(
        snap / "appendix.md",
        (
            "## Protected files (factory MUST NOT modify)\n"
            "## Gate commands (validator runs verbatim, in order)\n"
        ),
    )
    findings = _VERIFY.verify_snapshot(
        mode="calc", snapshot_dir=snap, manifest_path=snap / "snapshot-exclude.manifest"
    )
    assert "verbatim-constitution" not in _classes(findings)


# --------------------------------------------------------------------- #
# Class 8: dangling links -- intentional omissions vs genuine rot
# --------------------------------------------------------------------- #


def test_class8_link_into_excluded_directory_is_intentional_omission(
    tmp_path: Path,
) -> None:
    """B3 (Step 16): a link whose resolved target lies under a manifest
    DIRECTORY-PREFIX exclude (here ``runs/``) is an INTENTIONAL omission in a
    curated export, NOT rot -- the manifest documents the choice. Mirrors a
    shipped doc that references the curated-out documentation/archive/ tree.
    Must NOT be flagged."""
    snap = _bare_snapshot(tmp_path, "snap_excluded_dir_link_ok")
    _write(
        snap / "documentation" / "index.md",
        "See the [old telemetry](../runs/2026/iter/log.txt).\n",
    )
    findings = _VERIFY.verify_snapshot(
        mode="factory", snapshot_dir=snap, manifest_path=snap / "snapshot-exclude.manifest"
    )
    assert "dangling-excluded-link" not in _classes(findings)
    assert _VERIFY.main(["--type", "factory", str(snap)]) == 0


def test_class8_basename_glob_collision_still_flagged(tmp_path: Path) -> None:
    """Tightened B3 (Step 16): only DIRECTORY-PREFIX excludes mark an intentional
    omission. A genuinely-broken link whose basename merely COLLIDES with a bare
    basename-glob exclude (here ``plan.md``) is STILL flagged as rot -- it is not
    under a curated-out tree. Guards against B3 silently masking real doc-rot."""
    manifest = _FIXTURE_MANIFEST + "[factory] plan.md\n"
    snap = _bare_snapshot(tmp_path, "snap_basename_collision", manifest=manifest)
    _write(
        snap / "documentation" / "wiki" / "roadmap.md",
        "See the [feature plan](../feature-x/plan.md).\n",
    )
    findings = _VERIFY.verify_snapshot(
        mode="factory", snapshot_dir=snap, manifest_path=snap / "snapshot-exclude.manifest"
    )
    assert "dangling-excluded-link" in _classes(findings)
    details = " ".join(f.detail for f in findings if f.cls == "dangling-excluded-link")
    assert "feature-x/plan.md" in details


def test_class8_factory_genuine_rot_still_flagged(tmp_path: Path) -> None:
    """B3 must NOT mask genuine rot: a link to a target that is absent AND not
    matched by any manifest exclude pattern (a deleted image, a stale path) is
    still flagged in factory mode."""
    snap = _bare_snapshot(tmp_path, "snap_factory_rot")
    _write(
        snap / "documentation" / "wiki" / "ui.md",
        "![flow](../images/flow.png)\nSee the [old plan](../plans/phase-9.md).\n",
    )
    findings = _VERIFY.verify_snapshot(
        mode="factory", snapshot_dir=snap, manifest_path=snap / "snapshot-exclude.manifest"
    )
    assert "dangling-excluded-link" in _classes(findings)
    details = " ".join(f.detail for f in findings if f.cls == "dangling-excluded-link")
    assert "images/flow.png" in details
    assert "plans/phase-9.md" in details
    assert _VERIFY.main(["--type", "factory", str(snap)]) == 1


def test_class8_link_to_present_path_passes(tmp_path: Path) -> None:
    """A link to a NON-excluded path must NOT trip class 8."""
    snap = _bare_snapshot(tmp_path, "snap_ok_link")
    _write(snap / "README.md", "See [main](src/void_furnace/main.py).\n")
    _write(snap / "src" / "void_furnace" / "main.py", "x = 1\n")
    findings = _VERIFY.verify_snapshot(
        mode="factory", snapshot_dir=snap, manifest_path=snap / "snapshot-exclude.manifest"
    )
    assert "dangling-excluded-link" not in _classes(findings)


def test_class8_link_to_restubbed_prompt_path_not_flagged(tmp_path: Path) -> None:
    """REGRESSION (high bug): a link to a manifest-EXCLUDED prompt path whose
    builder RE-STUBS the file (so a stub EXISTS at that path) must NOT be
    flagged by class 8. Pattern-based #8 false-failed here -- the path matches
    an exclude PATTERN but the target file is present in the snapshot.

    This test FAILS if #8 reverts to pattern-matching: the link target
    ``src/void_furnace/prompts/critic.md`` matches the exclude glob
    ``src/void_furnace/prompts/*.md`` but the stub file is present, so an
    existence-based #8 leaves it alone."""
    snap = _bare_snapshot(tmp_path, "snap_restubbed_link")
    # A re-stubbed prompt occupies the excluded path (the builder's output).
    _write(
        snap / "src" / "void_furnace" / "prompts" / "critic.md",
        f"{_VERIFY.STUB_PROMPT_MARKER}\n\n# Critic (stub)\n\nplaceholder\n",
    )
    # A shipped doc links to that re-stubbed prompt (mirrors the real
    # master_plan.md -> critic.md case that false-failed pattern-based #8).
    _write(
        snap / "documentation" / "master_plan.md",
        "The critic role is governed by [critic.md](../src/void_furnace/prompts/critic.md).\n",
    )
    findings = _VERIFY.verify_snapshot(
        mode="factory", snapshot_dir=snap, manifest_path=snap / "snapshot-exclude.manifest"
    )
    # The stub target EXISTS -> not dangling. (And it is a legitimate stub, so
    # class 2 does not fire either.)
    assert "dangling-excluded-link" not in _classes(findings)
    assert "excluded-path-present" not in _classes(findings)


def test_class4_and_8_dangling_constitution_link_reported_once(tmp_path: Path) -> None:
    """DEDUPE: a calc snapshot whose README links an OMITTED constitution doc
    yields EXACTLY ONE finding for that (file, target) pair -- the
    constitution-specific class 4, not also class 8."""
    snap = _bare_snapshot(tmp_path, "snap_dedupe")
    # README links MISSION.md, which is omitted from a calc snapshot (absent).
    _write(snap / "README.md", "Governed by [the mission](MISSION.md).\n")
    findings = _VERIFY.verify_snapshot(
        mode="calc", snapshot_dir=snap, manifest_path=snap / "snapshot-exclude.manifest"
    )
    dangling = [
        f
        for f in findings
        if f.cls in ("dangling-constitution-ref", "dangling-excluded-link")
        and f.path == "README.md"
    ]
    assert len(dangling) == 1, f"expected exactly one dangling finding, got: {dangling}"
    assert dangling[0].cls == "dangling-constitution-ref"


def test_class8_calc_dangling_non_constitution_link_flagged(tmp_path: Path) -> None:
    """In a calc snapshot, a dangling link to a NON-constitution absent target
    is flagged by class 8 (existence-based, both modes)."""
    snap = _bare_snapshot(tmp_path, "snap_calc_dangling")
    _write(snap / "README.md", "See the [design appendix](docs/appendix.md).\n")
    findings = _VERIFY.verify_snapshot(
        mode="calc", snapshot_dir=snap, manifest_path=snap / "snapshot-exclude.manifest"
    )
    assert "dangling-excluded-link" in _classes(findings)
    assert any(
        f.path == "README.md" and "docs/appendix.md" in f.detail
        for f in findings
        if f.cls == "dangling-excluded-link"
    )


def test_class8_link_to_existing_directory_not_flagged(tmp_path: Path) -> None:
    """FIX A (false positive): a markdown link to an EXISTING DIRECTORY resolves
    to a non-file, so it is NOT in the file-only ``present`` set -- but the
    directory EXISTS in the snapshot, so #8 must NOT flag it. Covers both a
    same-dir directory link (``archive/``) and a parent-escaping one
    (``../../harness/``) that still lands on a real directory in the tree."""
    snap = _bare_snapshot(tmp_path, "snap_dir_link")
    # Real directories (created by writing a file inside each).
    _write(snap / "documentation" / "archive" / "old.md", "# archived\n")
    _write(snap / "harness" / "README.md", "# harness\n")
    # A doc that links to those directories (trailing slash, directory targets).
    _write(
        snap / "documentation" / "master_plan.md",
        "See [archive/](archive/) and the [harness dir](../../harness/).\n",
    )
    findings = _VERIFY.verify_snapshot(
        mode="factory", snapshot_dir=snap, manifest_path=snap / "snapshot-exclude.manifest"
    )
    dir_links = [
        f
        for f in findings
        if f.cls == "dangling-excluded-link" and f.path == "documentation/master_plan.md"
    ]
    assert dir_links == [], f"directory links must not be flagged, got: {dir_links}"


def test_class8_code_file_link_fragment_not_extracted(tmp_path: Path) -> None:
    """FIX B.1 (false positive): a ``](...)`` occurrence inside a ``.py`` SOURCE
    file (an f-string / template fragment like ``{pr_url}``) is NOT a markdown
    doc link -- class 8 must skip code files entirely and never extract it."""
    snap = _bare_snapshot(tmp_path, "snap_code_fragment")
    _write(
        snap / "src" / "void_furnace_ui" / "app.py",
        'def render(pr_url: str) -> str:\n    return f"[PR]({pr_url})"  # not a doc link\n',
    )
    findings = _VERIFY.verify_snapshot(
        mode="factory", snapshot_dir=snap, manifest_path=snap / "snapshot-exclude.manifest"
    )
    py_links = [
        f for f in findings if f.cls == "dangling-excluded-link" and f.path.endswith("app.py")
    ]
    assert py_links == [], f"code-file link fragments must not be flagged, got: {py_links}"


def test_class8_markdown_code_block_fragment_not_extracted(tmp_path: Path) -> None:
    """FIX B.2/B.3 (false positive): a ``](...)`` inside a FENCED code block (and
    an inline code span) in a markdown file is EXAMPLE code, not a real link --
    class 8 must strip code blocks/spans before extracting, and reject the
    non-path-shaped ``{pr_url}`` / bare-identifier fragments either way."""
    snap = _bare_snapshot(tmp_path, "snap_md_code_block")
    _write(
        snap / "documentation" / "guide.md",
        (
            "# Guide\n\n"
            "Inline example: `[label]({pr_url})` is a template.\n\n"
            "```python\n"
            'return f"[PR]({pr_url})"\n'
            'link = "[x](arg)"\n'
            "```\n\n"
            "End of guide.\n"
        ),
    )
    findings = _VERIFY.verify_snapshot(
        mode="factory", snapshot_dir=snap, manifest_path=snap / "snapshot-exclude.manifest"
    )
    md_links = [
        f
        for f in findings
        if f.cls == "dangling-excluded-link" and f.path == "documentation/guide.md"
    ]
    assert md_links == [], f"code-block link fragments must not be flagged, got: {md_links}"


def test_class8_real_markdown_link_to_absent_file_still_flagged(tmp_path: Path) -> None:
    """NO FALSE NEGATIVE: after Fix A + B, a REAL markdown link in a doc file to
    a truly-absent FILE target is STILL flagged. Guards against the fixes
    over-suppressing genuine dangling links."""
    snap = _bare_snapshot(tmp_path, "snap_real_absent_link")
    _write(
        snap / "documentation" / "index.md",
        "See the [missing appendix](appendix/D-id-formats.md).\n",
    )
    findings = _VERIFY.verify_snapshot(
        mode="factory", snapshot_dir=snap, manifest_path=snap / "snapshot-exclude.manifest"
    )
    assert "dangling-excluded-link" in _classes(findings)
    assert any(
        f.path == "documentation/index.md" and "appendix/D-id-formats.md" in f.detail
        for f in findings
        if f.cls == "dangling-excluded-link"
    )


# --------------------------------------------------------------------- #
# manifest resolution + CLI wiring
# --------------------------------------------------------------------- #


def test_manifest_default_repo_root_when_no_local(tmp_path: Path) -> None:
    """With no --manifest and no snapshot-local manifest, fall back to repo root."""
    snap = tmp_path / "snap_no_manifest"
    snap.mkdir()
    _write(snap / "README.md", "# clean\n")
    # No snapshot-local manifest -> resolver uses the repo-root manifest.
    rc = _VERIFY.main(["--type", "factory", str(snap)])
    assert rc == 0


def test_missing_snapshot_dir_errors() -> None:
    rc = _VERIFY.main(["--type", "factory", "/nonexistent/snapshot/dir/xyz"])
    assert rc == 2


def test_snapshot_via_flag(tmp_path: Path) -> None:
    """The --snapshot flag is accepted as an alternative to the positional arg."""
    out = _build_clean_factory_snapshot(tmp_path)
    assert _VERIFY.main(["--type", "factory", "--snapshot", str(out)]) == 0


def test_reuses_builder_primitives() -> None:
    """The verifier imports the builder's manifest/marker primitives (one
    source of truth), not its own divergent copies.

    The verifier loads the builder INTERNALLY (``_VERIFY._BUILDER``); its
    re-exported helpers must be the SAME objects as that internal builder
    module's (identity), proving it never re-implements manifest matching.
    (``_BUILD`` here is a SEPARATE importlib load by this test, so its
    function objects are distinct -- we assert behavioral equivalence for it.)
    """
    builder = _VERIFY._BUILDER
    assert _VERIFY.load_manifest is builder.load_manifest
    assert _VERIFY.path_excluded is builder.path_excluded
    assert _VERIFY.matches_dir_prefix is builder.matches_dir_prefix
    assert _VERIFY.FACTORY_STUB_PROMPT_GLOBS is builder.FACTORY_STUB_PROMPT_GLOBS
    assert _VERIFY.STUB_PROMPT_MARKER == _BUILD.STUB_PROMPT_MARKER
    # Behavioral equivalence against the test's own builder load.
    assert _VERIFY.STUB_PROMPT_MARKER == builder.STUB_PROMPT_MARKER
    assert _VERIFY.FACTORY_STUB_PROMPT_GLOBS == _BUILD.FACTORY_STUB_PROMPT_GLOBS


def test_collects_all_findings_not_just_first(tmp_path: Path) -> None:
    """The gate reports ALL findings across classes, not just the first."""
    snap = _bare_snapshot(tmp_path, "snap_multi")
    _write(snap / "src" / "leak.py", 'T = "ghp_A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6Q7r8"\n')
    _write(snap / ".plan-expedite-state", "x\n")
    _write(snap / "documentation" / "n.md", "References Alpha4Gate here.\n")
    findings = _VERIFY.verify_snapshot(
        mode="factory",
        snapshot_dir=snap,
        manifest_path=snap / "snapshot-exclude.manifest",
        cross_project_names=("Alpha4Gate",),
    )
    classes = _classes(findings)
    assert {"secret-pattern", "excluded-path-present", "cross-project-ref"} <= classes
