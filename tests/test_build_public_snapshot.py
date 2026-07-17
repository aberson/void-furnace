"""Tests for scripts/build-public-snapshot.py (Phase OSS Step 3 / OSS3).

The public-snapshot builder produces a curated, history-free export of a
source repo. These tests build against a TINY git FIXTURE repo created in
``tmp_path`` -- NEVER the real void_furnace repo -- and assert:

  - every manifest-excluded path is ABSENT from the snapshot tree;
  - factory mode substitutes STUB prompts (marker present, real sentinel
    content gone);
  - the snapshot has EXACTLY one git commit;
  - the source repo's git state is UNCHANGED across a build;
  - calc mode does NOT factory-stub and honors calc-tagged exclusions;
  - a re-run (idempotency) still yields a valid single-commit snapshot.

The script is dash-named (``build-public-snapshot.py``), not a valid
Python module name, so we importlib-load it by path -- mirroring
``tests/test_harness/test_backfill_script.py``.
"""

from __future__ import annotations

import importlib.util
import subprocess
from pathlib import Path
from types import ModuleType

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[1]
_SCRIPT = _REPO_ROOT / "scripts" / "build-public-snapshot.py"

# Sentinel "real prompt" content the fixture ships; a correct factory
# build must REPLACE this with a stub, so its absence in the snapshot is
# the proof the real bytes never shipped.
_REAL_CODER = "REAL-CODER-SECRET-PROMPT do not publish 0xC0DE"
_REAL_CRITIC = "REAL-CRITIC-SECRET-PROMPT do not publish 0xC817"


def _load_module() -> ModuleType:
    """Load the dash-named script as a module via importlib."""
    spec = importlib.util.spec_from_file_location("build_public_snapshot", _SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


_MOD = _load_module()


def _git(args: list[str], cwd: Path) -> str:
    """Run git in ``cwd`` with pinned identity; return stdout."""
    proc = subprocess.run(
        [
            "git",
            "-c",
            "user.name=Fixture",
            "-c",
            "user.email=fixture@test.invalid",
            *args,
        ],
        cwd=str(cwd),
        check=True,
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    return proc.stdout


def _write(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")


def _make_fixture_repo(tmp_path: Path) -> Path:
    """Create a tiny tracked git repo standing in for the real source.

    Tracked layout:
      README.md                              normal file (survives)
      src/void_furnace/main.py               normal file (survives)
      harness/v1/prompts/coder.md            REAL prompt (excluded+stubbed)
      src/void_furnace/prompts/critic.md     REAL prompt (excluded+stubbed)
      .plan-expedite-state                   operator state (excluded)
      MISSION.md                             calc constitution (calc-excluded)
      FACTORY_RULES.md                       calc constitution (calc-excluded)
      CLAUDE.md                              calc constitution (calc-excluded)
      snapshot-exclude.manifest              the manifest the build reads
    """
    src = tmp_path / "src_repo"
    src.mkdir()
    _git(["init", "-q"], cwd=src)

    _write(src / "README.md", "# Fixture project\n")
    _write(src / "src" / "void_furnace" / "main.py", "def main() -> int:\n    return 0\n")
    _write(src / "harness" / "v1" / "prompts" / "coder.md", _REAL_CODER + "\n")
    _write(src / "src" / "void_furnace" / "prompts" / "critic.md", _REAL_CRITIC + "\n")
    _write(src / ".plan-expedite-state", "phase=OSS\nstep=3\n")
    # The three-doc calc constitution (all [calc]-excluded by the real
    # manifest). Filled out so a calc build proves all three drop, not just
    # MISSION.md.
    _write(src / "MISSION.md", "Fixture calc mission — do not publish.\n")
    _write(src / "FACTORY_RULES.md", "Fixture calc factory rules — do not publish.\n")
    _write(src / "CLAUDE.md", "Fixture calc code-style constitution — do not publish.\n")

    manifest = (
        "# fixture manifest\n"
        "[factory] harness/*/prompts/*.md\n"
        "[factory] src/void_furnace/prompts/*.md\n"
        ".plan-expedite-state*\n"
        "[calc] MISSION.md\n"
        "[calc] FACTORY_RULES.md\n"
        "[calc] CLAUDE.md\n"
    )
    _write(src / "snapshot-exclude.manifest", manifest)

    _git(["add", "-A"], cwd=src)
    _git(["commit", "-q", "-m", "fixture initial"], cwd=src)
    return src


def _commit_count(repo: Path) -> int:
    return int(_git(["rev-list", "--count", "HEAD"], cwd=repo).strip())


def _src_state(src: Path) -> tuple[str, str]:
    """Capture (HEAD sha, porcelain status) to prove the source is untouched."""
    head = _git(["rev-parse", "HEAD"], cwd=src).strip()
    status = subprocess.run(
        ["git", "status", "--porcelain"],
        cwd=str(src),
        check=True,
        capture_output=True,
        text=True,
        encoding="utf-8",
    ).stdout
    return head, status


# --------------------------------------------------------------------- #
# factory mode
# --------------------------------------------------------------------- #


def test_factory_excludes_manifest_paths(tmp_path: Path) -> None:
    src = _make_fixture_repo(tmp_path)
    out = tmp_path / "out_factory"
    rc = _MOD.main(["--type", "factory", "--src", str(src), "--out", str(out)])
    assert rc == 0

    # Manifest-excluded operator state must be absent.
    assert not (out / ".plan-expedite-state").exists()
    # Survivors present.
    assert (out / "README.md").exists()
    assert (out / "src" / "void_furnace" / "main.py").exists()


def test_factory_stubs_prompts_not_real_content(tmp_path: Path) -> None:
    src = _make_fixture_repo(tmp_path)
    out = tmp_path / "out_factory"
    assert _MOD.main(["--type", "factory", "--src", str(src), "--out", str(out)]) == 0

    coder = out / "harness" / "v1" / "prompts" / "coder.md"
    critic = out / "src" / "void_furnace" / "prompts" / "critic.md"

    # Prompt files EXIST (so the loader still functions)...
    assert coder.is_file()
    assert critic.is_file()

    coder_body = coder.read_text(encoding="utf-8")
    critic_body = critic.read_text(encoding="utf-8")

    # ...but carry the STUB marker, NOT the real sentinel content.
    assert _MOD.STUB_PROMPT_MARKER in coder_body
    assert _MOD.STUB_PROMPT_MARKER in critic_body
    assert _REAL_CODER not in coder_body
    assert _REAL_CRITIC not in critic_body


def test_snapshot_has_exactly_one_commit(tmp_path: Path) -> None:
    src = _make_fixture_repo(tmp_path)
    out = tmp_path / "out_factory"
    assert _MOD.main(["--type", "factory", "--src", str(src), "--out", str(out)]) == 0
    assert _commit_count(out) == 1


def test_source_repo_unchanged_after_build(tmp_path: Path) -> None:
    src = _make_fixture_repo(tmp_path)
    before = _src_state(src)
    out = tmp_path / "out_factory"
    assert _MOD.main(["--type", "factory", "--src", str(src), "--out", str(out)]) == 0
    after = _src_state(src)
    assert before == after, "source repo git state changed across a build"


def test_idempotent_rerun_single_commit(tmp_path: Path) -> None:
    src = _make_fixture_repo(tmp_path)
    out = tmp_path / "out_factory"
    assert _MOD.main(["--type", "factory", "--src", str(src), "--out", str(out)]) == 0
    # Second run over a non-empty --out clears + rebuilds -- now requires
    # --force (Finding 2: a non-empty --out is refused without it).
    assert _MOD.main(["--type", "factory", "--src", str(src), "--out", str(out), "--force"]) == 0
    assert _commit_count(out) == 1
    # Stub still present, real content still gone after the rebuild.
    coder_body = (out / "harness" / "v1" / "prompts" / "coder.md").read_text(encoding="utf-8")
    assert _MOD.STUB_PROMPT_MARKER in coder_body
    assert _REAL_CODER not in coder_body


# --------------------------------------------------------------------- #
# calc mode
# --------------------------------------------------------------------- #


def test_calc_mode_no_factory_stubbing(tmp_path: Path) -> None:
    src = _make_fixture_repo(tmp_path)
    out = tmp_path / "out_calc"
    assert _MOD.main(["--type", "calc", "--src", str(src), "--out", str(out)]) == 0

    # In calc mode the factory prompt-exclusion globs are [factory]-scoped,
    # so the prompt files are NOT excluded AND NOT stubbed -- they copy
    # verbatim (real content present, marker absent).
    coder = out / "harness" / "v1" / "prompts" / "coder.md"
    assert coder.is_file()
    coder_body = coder.read_text(encoding="utf-8")
    assert _REAL_CODER in coder_body
    assert _MOD.STUB_PROMPT_MARKER not in coder_body


def test_calc_mode_applies_calc_tagged_exclusion(tmp_path: Path) -> None:
    src = _make_fixture_repo(tmp_path)
    out = tmp_path / "out_calc"
    assert _MOD.main(["--type", "calc", "--src", str(src), "--out", str(out)]) == 0

    # The full three-doc calc constitution must be excluded in calc mode...
    assert not (out / "MISSION.md").exists()
    assert not (out / "FACTORY_RULES.md").exists()
    assert not (out / "CLAUDE.md").exists()
    # ...and the common .plan-expedite-state exclusion still applies.
    assert not (out / ".plan-expedite-state").exists()


def test_factory_mode_keeps_calc_only_exclusion(tmp_path: Path) -> None:
    """A [calc]-tagged pattern must NOT apply in factory mode."""
    src = _make_fixture_repo(tmp_path)
    out = tmp_path / "out_factory"
    assert _MOD.main(["--type", "factory", "--src", str(src), "--out", str(out)]) == 0
    # The calc constitution docs are [calc]-only, so they survive a factory
    # build (the factory snapshot is not the calc snapshot).
    assert (out / "MISSION.md").exists()
    assert (out / "FACTORY_RULES.md").exists()
    assert (out / "CLAUDE.md").exists()


def _calc_fixture_repo(tmp_path: Path) -> Path:
    """Create a calc-LIKE source repo: the 3-doc constitution + a normal
    file + a README that LINKS the constitution docs, plus a manifest that
    mirrors the REAL manifest's [calc] constitution entries.

    Standalone from :func:`_make_fixture_repo` so it represents the calc
    target's shape (a calc repo has NO factory prompts) rather than the
    factory repo's.
    """
    src = tmp_path / "calc_src_repo"
    src.mkdir()
    _git(["init", "-q"], cwd=src)

    # The three-doc constitution that must be OMITTED from the public calc
    # snapshot. Sentinel bodies prove the real bytes never shipped.
    _write(src / "MISSION.md", "CALC-MISSION-SECRET — what to build, do not publish.\n")
    _write(src / "FACTORY_RULES.md", "CALC-RULES-SECRET — triage + gates, do not publish.\n")
    _write(src / "CLAUDE.md", "CALC-CLAUDE-SECRET — code style + gates, do not publish.\n")
    # A normal source file that must survive.
    _write(src / "src" / "foo.py", "def foo() -> int:\n    return 42\n")
    # A README that REFERENCES the omitted constitution docs (the dangling
    # ref the real Step-5 calc-repo README rewrite must fix; here we only
    # assert the build omits the targets, not the README rewrite).
    _write(
        src / "README.md",
        "# calc\n\nGoverned by [MISSION.md](MISSION.md), "
        "[FACTORY_RULES.md](FACTORY_RULES.md), and [CLAUDE.md](CLAUDE.md).\n",
    )

    # Mirror ONLY the real manifest's [calc] constitution entries so this
    # test exercises the same calc-tagged patterns the shipped manifest
    # carries (kept in sync via test_real_manifest_calc_constitution below).
    manifest = (
        "# calc fixture manifest (mirrors real manifest [calc] entries)\n"
        "[calc] MISSION.md\n"
        "[calc] FACTORY_RULES.md\n"
        "[calc] CLAUDE.md\n"
    )
    _write(src / "snapshot-exclude.manifest", manifest)

    _git(["add", "-A"], cwd=src)
    _git(["commit", "-q", "-m", "calc fixture initial"], cwd=src)
    return src


def test_calc_snapshot_omits_constitution_keeps_source_no_stubbing(tmp_path: Path) -> None:
    """A CALC-mode snapshot of a calc-like repo must:

    - OMIT all three constitution docs (MISSION/FACTORY_RULES/CLAUDE);
    - KEEP the normal source file;
    - NOT stub anything (calc has no factory prompts -> nothing stubbed).
    """
    src = _calc_fixture_repo(tmp_path)
    out = tmp_path / "out_calc_constitution"
    result = _MOD.build_snapshot(
        mode="calc",
        src=src,
        out=out,
        manifest_path=src / "snapshot-exclude.manifest",
    )

    # The three constitution docs are ABSENT from the snapshot tree.
    assert not (out / "MISSION.md").exists()
    assert not (out / "FACTORY_RULES.md").exists()
    assert not (out / "CLAUDE.md").exists()
    # ...and none were copied.
    assert "MISSION.md" not in result["copied"]
    assert "FACTORY_RULES.md" not in result["copied"]
    assert "CLAUDE.md" not in result["copied"]

    # The normal source file is PRESENT (README survives too).
    assert (out / "src" / "foo.py").is_file()
    assert "src/foo.py" in result["copied"]
    assert (out / "README.md").is_file()

    # Calc mode stubs NOTHING (no factory prompts in a calc repo).
    assert result["stubbed"] == []


def test_real_manifest_calc_constitution() -> None:
    """The shipped repo-root manifest must carry exactly the three calc
    constitution exclusions under the [calc] scope (Step 5 deliverable).

    Locks the real manifest to the [calc] entries the calc fixture mirrors,
    so a future edit to either side fails loudly rather than silently
    diverging (no producer/consumer drift)."""
    real = _REPO_ROOT / "snapshot-exclude.manifest"
    calc_patterns = set(_MOD.load_manifest(real, mode="calc"))
    constitution = {"MISSION.md", "FACTORY_RULES.md", "CLAUDE.md"}
    assert constitution <= calc_patterns, (
        f"calc manifest missing constitution exclusion(s): {constitution - calc_patterns}"
    )
    # In factory mode the constitution docs are NOT excluded (they are
    # [calc]-scoped only).
    factory_patterns = set(_MOD.load_manifest(real, mode="factory"))
    assert not (constitution & factory_patterns)


# --------------------------------------------------------------------- #
# fail-loud preconditions
# --------------------------------------------------------------------- #


def test_src_not_a_git_repo_fails(tmp_path: Path) -> None:
    not_a_repo = tmp_path / "plain_dir"
    not_a_repo.mkdir()
    out = tmp_path / "out"
    rc = _MOD.main(["--type", "factory", "--src", str(not_a_repo), "--out", str(out)])
    assert rc == 2
    assert not out.exists()


def test_out_inside_src_fails(tmp_path: Path) -> None:
    src = _make_fixture_repo(tmp_path)
    out = src / "nested_out"
    rc = _MOD.main(["--type", "factory", "--src", str(src), "--out", str(out)])
    assert rc == 2


def test_missing_manifest_fails(tmp_path: Path) -> None:
    src = _make_fixture_repo(tmp_path)
    out = tmp_path / "out"
    bad_manifest = tmp_path / "nope.manifest"
    rc = _MOD.main(
        [
            "--type",
            "factory",
            "--src",
            str(src),
            "--out",
            str(out),
            "--manifest",
            str(bad_manifest),
        ]
    )
    assert rc == 2


# --------------------------------------------------------------------- #
# unit-level matching helpers
# --------------------------------------------------------------------- #


def test_path_excluded_directory_prefix() -> None:
    pats = ["runs/"]
    assert _MOD.path_excluded("runs/a/b.txt", pats)
    assert _MOD.path_excluded("runs", pats)
    assert not _MOD.path_excluded("runsfoo/x", pats)


def test_path_excluded_basename_glob() -> None:
    pats = [".plan-expedite-state*"]
    assert _MOD.path_excluded(".plan-expedite-state", pats)
    assert _MOD.path_excluded("sub/dir/.plan-expedite-state.json", pats)
    assert not _MOD.path_excluded("keep.txt", pats)


def test_load_manifest_scope_filtering(tmp_path: Path) -> None:
    manifest = tmp_path / "m.manifest"
    manifest.write_text(
        "# comment\ncommon-pattern\n[factory] factory-only\n[calc] calc-only\n",
        encoding="utf-8",
    )
    factory = _MOD.load_manifest(manifest, mode="factory")
    calc = _MOD.load_manifest(manifest, mode="calc")
    assert "common-pattern" in factory and "factory-only" in factory
    assert "calc-only" not in factory
    assert "common-pattern" in calc and "calc-only" in calc
    assert "factory-only" not in calc


def test_real_manifest_parses() -> None:
    """The shipped repo-root manifest must parse cleanly in both modes."""
    real = _REPO_ROOT / "snapshot-exclude.manifest"
    for mode in ("factory", "calc"):
        patterns = _MOD.load_manifest(real, mode=mode)
        assert isinstance(patterns, list)
        # The factory prompt exclusions are present in factory mode.
        if mode == "factory":
            assert "harness/*/prompts/*.md" in patterns


# --------------------------------------------------------------------- #
# Finding 1: commit must succeed under global commit.gpgsign=true
# --------------------------------------------------------------------- #


def test_commit_succeeds_with_global_gpgsign_true(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Snapshot commit must not fail (exit 128) when the operator has a
    global ``commit.gpgsign=true`` and no usable GPG agent.

    Simulate the hostile global config via ``GIT_CONFIG_GLOBAL`` pointing
    at a temp config that turns on signing AND points ``gpg.program`` at a
    binary that always fails -- so signing WOULD abort the commit unless
    the generated <out> repo opts out (commit.gpgsign=false scoped to out).
    """
    src = _make_fixture_repo(tmp_path)
    out = tmp_path / "out_factory"

    fake_global = tmp_path / "fake_gitconfig"
    # `false` is guaranteed-fail (exit 1) on POSIX; on Windows git ships
    # its own usr/bin/false via the bundled MSYS, and "false" as a program
    # name that does not exist also fails the sign step -- either way the
    # commit would abort if signing were attempted.
    fake_global.write_text(
        "[commit]\n\tgpgsign = true\n[gpg]\n\tprogram = false\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(fake_global))
    # Make sure no system config quietly overrides our fake global.
    monkeypatch.setenv("GIT_CONFIG_SYSTEM", str(tmp_path / "nonexistent_system_config"))

    rc = _MOD.main(["--type", "factory", "--src", str(src), "--out", str(out)])
    assert rc == 0
    assert _commit_count(out) == 1
    # The opt-out is scoped to the generated repo only.
    out_sign = _git(["config", "--local", "commit.gpgsign"], cwd=out).strip()
    assert out_sign == "false"


# --------------------------------------------------------------------- #
# Finding 2: --force gates clearing a non-empty --out
# --------------------------------------------------------------------- #


def test_nonempty_out_without_force_refuses(tmp_path: Path) -> None:
    src = _make_fixture_repo(tmp_path)
    out = tmp_path / "out_factory"
    # Pre-populate --out with an unrelated file -> non-empty.
    out.mkdir()
    sentinel = out / "DO_NOT_DELETE.txt"
    sentinel.write_text("precious\n", encoding="utf-8")

    rc = _MOD.main(["--type", "factory", "--src", str(src), "--out", str(out)])
    assert rc == 2
    # The pre-existing content must be UNTOUCHED (not cleared).
    assert sentinel.is_file()
    assert sentinel.read_text(encoding="utf-8") == "precious\n"


def test_nonempty_out_with_force_overwrites(tmp_path: Path) -> None:
    src = _make_fixture_repo(tmp_path)
    out = tmp_path / "out_factory"
    out.mkdir()
    (out / "DO_NOT_DELETE.txt").write_text("precious\n", encoding="utf-8")

    rc = _MOD.main(["--type", "factory", "--src", str(src), "--out", str(out), "--force"])
    assert rc == 0
    # --force cleared the prior content and rebuilt a fresh snapshot.
    assert not (out / "DO_NOT_DELETE.txt").exists()
    assert (out / "README.md").exists()
    assert _commit_count(out) == 1


def test_empty_out_needs_no_force(tmp_path: Path) -> None:
    """An existing-but-EMPTY --out builds without --force."""
    src = _make_fixture_repo(tmp_path)
    out = tmp_path / "out_factory"
    out.mkdir()  # exists, empty
    rc = _MOD.main(["--type", "factory", "--src", str(src), "--out", str(out)])
    assert rc == 0
    assert (out / "README.md").exists()


def test_absent_out_needs_no_force(tmp_path: Path) -> None:
    """A not-yet-existing --out builds without --force."""
    src = _make_fixture_repo(tmp_path)
    out = tmp_path / "brand_new_out"
    rc = _MOD.main(["--type", "factory", "--src", str(src), "--out", str(out)])
    assert rc == 0
    assert (out / "README.md").exists()


def test_force_does_not_bypass_out_inside_src_guard(tmp_path: Path) -> None:
    """--force must NOT relax the src/parent/root safety guards."""
    src = _make_fixture_repo(tmp_path)
    out = src / "nested_out"
    out.mkdir()
    (out / "junk.txt").write_text("x\n", encoding="utf-8")
    # Even with --force, an --out inside --src is refused.
    rc = _MOD.main(["--type", "factory", "--src", str(src), "--out", str(out), "--force"])
    assert rc == 2
    # And the content inside src is left alone.
    assert (out / "junk.txt").is_file()


# --------------------------------------------------------------------- #
# Finding 3: stub set == prompt-exclusion globs (no producer/consumer drift)
# --------------------------------------------------------------------- #


def test_fifth_prompt_role_is_stubbed_not_dropped(tmp_path: Path) -> None:
    """A 5th prompt role (validator.md) must be BOTH absent-as-real AND
    present-as-stub -- proving the stub set derives from the exclusion
    globs, not a hardcoded role list (no silent drop)."""
    src = _make_fixture_repo(tmp_path)
    real_validator = "REAL-VALIDATOR-SECRET-PROMPT do not publish 0xVA11D"
    _write(src / "harness" / "v1" / "prompts" / "validator.md", real_validator + "\n")
    _git(["add", "-A"], cwd=src)
    _git(["commit", "-q", "-m", "add validator prompt"], cwd=src)

    out = tmp_path / "out_factory"
    assert _MOD.main(["--type", "factory", "--src", str(src), "--out", str(out)]) == 0

    validator = out / "harness" / "v1" / "prompts" / "validator.md"
    # Present (loader still functions)...
    assert validator.is_file()
    body = validator.read_text(encoding="utf-8")
    # ...as a STUB, with the real bytes GONE (not silently dropped).
    assert _MOD.STUB_PROMPT_MARKER in body
    assert real_validator not in body


def test_manifest_prompt_globs_match_stub_globs() -> None:
    """Single source of truth: the manifest's [factory] prompt globs MUST
    equal FACTORY_STUB_PROMPT_GLOBS. If they drift, an excluded prompt
    file would be dropped without a stub (the Finding-3 defect)."""
    real = _REPO_ROOT / "snapshot-exclude.manifest"
    factory_patterns = _MOD.load_manifest(real, mode="factory")
    prompt_patterns = {p for p in factory_patterns if p.endswith("prompts/*.md")}
    assert prompt_patterns == set(_MOD.FACTORY_STUB_PROMPT_GLOBS)


# --------------------------------------------------------------------- #
# Finding 4: empty snapshot fails loudly + leaves --out untouched
# --------------------------------------------------------------------- #


def test_empty_snapshot_fails_loud(tmp_path: Path) -> None:
    """If every tracked file is excluded, fail loud (exit 2) and DO NOT
    create a half-built --out."""
    src = tmp_path / "empty_src"
    src.mkdir()
    _git(["init", "-q"], cwd=src)
    # Only one tracked file -- and the manifest excludes everything via `*`.
    _write(src / "only.txt", "content\n")
    _write(src / "snapshot-exclude.manifest", "*\n")
    _git(["add", "-A"], cwd=src)
    _git(["commit", "-q", "-m", "init"], cwd=src)

    out = tmp_path / "out"
    rc = _MOD.main(["--type", "factory", "--src", str(src), "--out", str(out)])
    assert rc == 2
    # No half-built tree left behind.
    assert not out.exists()


def test_empty_snapshot_leaves_existing_out_untouched(tmp_path: Path) -> None:
    """The empty-snapshot guard fires BEFORE the clear, so an existing
    (forced) --out keeps its prior content rather than being half-cleared."""
    src = tmp_path / "empty_src"
    src.mkdir()
    _git(["init", "-q"], cwd=src)
    _write(src / "only.txt", "content\n")
    _write(src / "snapshot-exclude.manifest", "*\n")
    _git(["add", "-A"], cwd=src)
    _git(["commit", "-q", "-m", "init"], cwd=src)

    out = tmp_path / "out"
    out.mkdir()
    (out / "keep.txt").write_text("keep\n", encoding="utf-8")
    # Even with --force, the empty-snapshot check fails first and leaves
    # the existing content untouched (the clear never runs).
    rc = _MOD.main(["--type", "factory", "--src", str(src), "--out", str(out), "--force"])
    assert rc == 2
    assert (out / "keep.txt").is_file()
    assert (out / "keep.txt").read_text(encoding="utf-8") == "keep\n"
