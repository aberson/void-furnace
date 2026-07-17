"""Tests for void_furnace.harness.cli (Phase M Steps M5 + M6).

The harness subcommands (``checkout`` / ``list`` / ``show`` / ``create``)
are operator-facing inspection + rollback + forking handles. ``create``
landed in M6.
"""

from __future__ import annotations

import json
import shutil
from pathlib import Path

import pytest

from void_furnace.harness import lineage as lineage_mod
from void_furnace.harness import loader
from void_furnace.main import build_parser

_REPO_ROOT = Path(__file__).resolve().parents[2]
_HARNESS_V0 = _REPO_ROOT / "harness" / "v0"
_HARNESS_V1 = _REPO_ROOT / "harness" / "v1"
_HARNESS_V5 = _REPO_ROOT / "harness" / "v5"

# Synthetic minimal lineage: the canonical v0 -> v1 starting DAG these
# `create` tests assume. Deliberately NOT the shipped harness/lineage.json
# -- that file now also carries a v2 node/edge (Phase OSS Step 7), and the
# create-mechanic tests below build their OWN v2 from v1 + assert exactly
# one v1->v2 edge. Seeding from a synthetic 2-node/1-edge DAG decouples
# these mechanic tests from shipped-lineage content drift.
_SYNTHETIC_LINEAGE_V0_V1 = {
    "nodes": [
        {"version": "v0", "origin": "backfill"},
        {"version": "v1", "origin": "manual"},
    ],
    "edges": [
        {
            "from": "v0",
            "to": "v1",
            "harness_origin": "manual",
            "improvement_title": "phase-m-multi-model-bootstrap",
            "outcome": "promoted",
            "ts": "2026-05-28T20:14:47+00:00",
        }
    ],
}


def _seed(tmp_path: Path) -> Path:
    """Stand up a tmp ``harness/`` with v1 on disk + a synthetic lineage.json
    referencing both v0 + v1. CURRENT points at v1.
    """
    harness_dir = tmp_path / "harness"
    target_v1 = harness_dir / "v1"
    shutil.copytree(_HARNESS_V1, target_v1)
    (harness_dir / loader.CURRENT_POINTER).write_text("v1\n", encoding="utf-8")
    (harness_dir / "lineage.json").write_text(
        json.dumps(_SYNTHETIC_LINEAGE_V0_V1, indent=2), encoding="utf-8"
    )
    return harness_dir


def _seed_with_v0(tmp_path: Path) -> Path:
    """Same as ``_seed`` but also copies harness/v0/ on-disk. The M6
    backfill ships v0 so the post-M6 tests can assume it's present.
    """
    harness_dir = _seed(tmp_path)
    shutil.copytree(_HARNESS_V0, harness_dir / "v0")
    return harness_dir


# ---------------------------------------------------------------------
# checkout
# ---------------------------------------------------------------------


def test_checkout_v1_updates_pointer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    harness_dir = _seed(tmp_path)
    monkeypatch.setenv("VF_HARNESS_DIR", str(harness_dir))
    # Flip the pointer away from v1 first so the checkout has something
    # to do.
    (harness_dir / loader.CURRENT_POINTER).write_text("vOLD\n", encoding="utf-8")

    parser = build_parser()
    args = parser.parse_args(["harness", "checkout", "v1"])
    rc = args.func(args)
    assert rc == 0
    assert (harness_dir / loader.CURRENT_POINTER).read_text(encoding="utf-8") == "v1\n"
    captured = capsys.readouterr()
    assert "checked out harness v1" in captured.out
    assert "next tick" in captured.out


def test_checkout_v0_no_dir_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """v0 exists in lineage but not on disk (M6 backfills the dir).
    Checkout MUST refuse with a clear error pointing at the missing
    directory.
    """
    harness_dir = _seed(tmp_path)
    monkeypatch.setenv("VF_HARNESS_DIR", str(harness_dir))

    parser = build_parser()
    args = parser.parse_args(["harness", "checkout", "v0"])
    rc = args.func(args)
    assert rc == 2
    captured = capsys.readouterr()
    assert "v0" in captured.err
    assert "no directory" in captured.err
    # CURRENT was NOT touched.
    assert (harness_dir / loader.CURRENT_POINTER).read_text(encoding="utf-8") == "v1\n"


# ---------------------------------------------------------------------
# list
# ---------------------------------------------------------------------


def test_list_returns_v0_pending_and_v1_resolved(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """`harness list` MUST include v0 from lineage (marked pending)
    alongside v1 on disk. The M6 backfill is what materializes v0/.
    """
    harness_dir = _seed(tmp_path)
    monkeypatch.setenv("VF_HARNESS_DIR", str(harness_dir))

    parser = build_parser()
    args = parser.parse_args(["harness", "list"])
    rc = args.func(args)
    assert rc == 0
    out = capsys.readouterr().out
    lines = out.strip().split("\n")
    # Both versions visible.
    assert any(line.startswith("v0") and "(pending)" in line for line in lines)
    assert any(line.startswith("v1") and "(current)" in line for line in lines)


def test_list_empty_when_no_versions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    harness_dir = tmp_path / "harness"
    harness_dir.mkdir()
    monkeypatch.setenv("VF_HARNESS_DIR", str(harness_dir))

    parser = build_parser()
    args = parser.parse_args(["harness", "list"])
    rc = args.func(args)
    assert rc == 0
    out = capsys.readouterr().out
    assert "no harness versions" in out


# ---------------------------------------------------------------------
# show
# ---------------------------------------------------------------------


def test_show_v1_prints_manifest_models_and_prompt_hashes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    harness_dir = _seed(tmp_path)
    monkeypatch.setenv("VF_HARNESS_DIR", str(harness_dir))

    parser = build_parser()
    args = parser.parse_args(["harness", "show", "v1"])
    rc = args.func(args)
    assert rc == 0
    out = capsys.readouterr().out
    # Manifest header + version field.
    assert "## manifest" in out
    assert '"version": "v1"' in out
    # Models section lists every assignment with provider + model_id.
    assert "## models" in out
    assert "triage: provider=anthropic_cli" in out
    assert "validator_adversarial: provider=deepseek" in out
    # Coder params surface in the show output (used by ops to confirm
    # tuning knobs are intact post-checkout).
    assert "params=" in out
    # Prompt hashes section + a sha256 hex.
    assert "## prompts (sha256)" in out
    assert any(len(line.split(":")[-1].strip()) == 64 for line in out.split("\n") if ":" in line)


def test_show_v1_prints_the_declared_profile(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """`harness show v1` prints the assembled profile (Phase FP Step 3 Done-when).

    v1 = robust: paid dual-critic, declared class agrees with assembled, 2 judges.
    """
    harness_dir = _seed(tmp_path)
    monkeypatch.setenv("VF_HARNESS_DIR", str(harness_dir))

    parser = build_parser()
    args = parser.parse_args(["harness", "show", "v1"])
    assert args.func(args) == 0
    out = capsys.readouterr().out

    assert "## profile (assembled)" in out
    assert "name: robust" in out
    assert "provider_class: paid" in out
    assert "declared_provider_class: paid (agrees)" in out
    # Both judges of the dual-critic panel are named with provider/model.
    assert "judges (2):" in out
    assert "validator_primary=anthropic_cli" in out
    assert "validator_adversarial=deepseek" in out


def test_show_v5_prints_the_local_only_single_critic_profile(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """`harness show v5` prints the local-only single-critic profile.

    v5 = Config B: local single-critic (coder-30b), 1 judge -- the other half of
    the Step 3 Done-when ("`harness show v1` and `... v5` print the profile").
    """
    harness_dir = _seed(tmp_path)
    shutil.copytree(_HARNESS_V5, harness_dir / "v5")
    monkeypatch.setenv("VF_HARNESS_DIR", str(harness_dir))

    parser = build_parser()
    args = parser.parse_args(["harness", "show", "v5"])
    assert args.func(args) == 0
    out = capsys.readouterr().out

    assert "## profile (assembled)" in out
    assert "name: local-only" in out
    assert "provider_class: local" in out
    assert "declared_provider_class: local (agrees)" in out
    assert "judges (1):" in out
    assert "validator=llamacpp/coder-30b" in out


def test_show_unknown_version_returns_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    harness_dir = _seed(tmp_path)
    monkeypatch.setenv("VF_HARNESS_DIR", str(harness_dir))

    parser = build_parser()
    args = parser.parse_args(["harness", "show", "vGHOST"])
    rc = args.func(args)
    assert rc == 2
    err = capsys.readouterr().err
    assert "vGHOST" in err


def test_show_drifted_manifest_surfaces_clean_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """`harness show` on a drifted manifest surfaces the guard error cleanly.

    cmd_show calls loader.load(), which raises ProfileDriftError; because it
    subclasses ValueError, cmd_show's `except ValueError` catches it → exit 2 +
    the stable code in stderr (not an ugly traceback). Guards the operator's
    "inspect a drifted version to diagnose it" flow + the ValueError-catch coupling.
    """
    harness_dir = _seed(tmp_path)
    # v1 is dual-critic; declare 1 judge so the block drifts vs models.toml.
    manifest_path = harness_dir / "v1" / "manifest.json"
    data = json.loads(manifest_path.read_text(encoding="utf-8"))
    data["profile"]["judges"] = ["validator"]
    manifest_path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    monkeypatch.setenv("VF_HARNESS_DIR", str(harness_dir))

    parser = build_parser()
    args = parser.parse_args(["harness", "show", "v1"])
    assert args.func(args) == 2
    err = capsys.readouterr().err
    assert "VF_PROFILE_DRIFT" in err


# ---------------------------------------------------------------------
# create (M6)
# ---------------------------------------------------------------------


def test_create_from_v1_produces_v2_with_clone_and_manifest(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """`harness create --from v1` clones v1 -> v2, rewrites manifest
    with parent=v1 + harness_origin='manual' + new fingerprint, appends
    a v1->v2 lineage edge with outcome='created'."""
    harness_dir = _seed_with_v0(tmp_path)
    monkeypatch.setenv("VF_HARNESS_DIR", str(harness_dir))

    parser = build_parser()
    args = parser.parse_args(["harness", "create", "--from", "v1"])
    rc = args.func(args)
    assert rc == 0

    v2 = harness_dir / "v2"
    assert v2.is_dir()
    # All artifacts cloned.
    assert (v2 / "manifest.json").is_file()
    assert (v2 / "models.toml").is_file()
    for role in ("triage", "coder", "critic", "retro"):
        assert (v2 / "prompts" / f"{role}.md").is_file()

    # Manifest updated -- parent + harness_origin + version flipped.
    manifest = json.loads((v2 / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["version"] == "v2"
    assert manifest["parent"] == "v1"
    assert manifest["harness_origin"] == "manual"
    assert "timestamp" in manifest
    # git_sha may be None when the tmp_path isn't a git repo; presence
    # is what we assert (None is a valid value for the field).
    assert "git_sha" in manifest
    # Fingerprint block present with the three expected hex digests.
    fp = manifest["fingerprint"]
    assert set(fp.keys()) == {"role_set_hash", "prompts_hash", "models_hash"}
    for k, v in fp.items():
        assert isinstance(v, str) and len(v) == 64, f"{k} should be sha256 hex"

    # Lineage gained a v1->v2 edge with outcome='created'.
    data = lineage_mod.read()
    versions = {n["version"] for n in data["nodes"]}
    assert "v2" in versions
    new_edges = [e for e in data["edges"] if e["from"] == "v1" and e["to"] == "v2"]
    assert len(new_edges) == 1
    edge = new_edges[0]
    assert edge["outcome"] == "created"
    assert edge["harness_origin"] == "manual"
    assert edge["improvement_title"] == "harness-create"

    # CURRENT did NOT move -- create is "branch", not "checkout".
    assert (harness_dir / loader.CURRENT_POINTER).read_text(encoding="utf-8") == "v1\n"

    out = capsys.readouterr().out
    assert "created harness v2 from v1" in out
    assert "CURRENT still points at 'v1'" in out


def test_create_from_nonexistent_parent_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    harness_dir = _seed_with_v0(tmp_path)
    monkeypatch.setenv("VF_HARNESS_DIR", str(harness_dir))

    parser = build_parser()
    args = parser.parse_args(["harness", "create", "--from", "vGHOST"])
    rc = args.func(args)
    assert rc == 2
    err = capsys.readouterr().err
    assert "vGHOST" in err
    assert "no directory" in err
    # Nothing was created.
    assert not (harness_dir / "v2").exists()


def test_create_twice_in_succession_produces_v2_then_v3(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Sequential creates from the same parent must increment."""
    harness_dir = _seed_with_v0(tmp_path)
    monkeypatch.setenv("VF_HARNESS_DIR", str(harness_dir))

    parser = build_parser()
    args = parser.parse_args(["harness", "create", "--from", "v1"])
    rc1 = args.func(args)
    assert rc1 == 0
    # Drain capsys between invocations so the second-create assertion
    # is unambiguous.
    capsys.readouterr()

    args = parser.parse_args(["harness", "create", "--from", "v1"])
    rc2 = args.func(args)
    assert rc2 == 0

    assert (harness_dir / "v2").is_dir()
    assert (harness_dir / "v3").is_dir()
    # Both versions in lineage with edges pointing to v1 as parent.
    data = lineage_mod.read()
    versions = {n["version"] for n in data["nodes"]}
    assert {"v0", "v1", "v2", "v3"} <= versions
    v3_edges = [e for e in data["edges"] if e["to"] == "v3"]
    assert len(v3_edges) == 1
    assert v3_edges[0]["from"] == "v1"
    assert v3_edges[0]["outcome"] == "created"


@pytest.mark.parametrize(
    "preexisting,expected_new",
    [
        ([], "v0"),
        (["v0"], "v1"),
        (["v0", "v1"], "v2"),
        (["v0", "v1", "v5"], "v6"),
        (["v0", "v1", "v1-experimental"], "v2"),  # non-numeric ignored
    ],
)
def test_next_version_picks_max_plus_one(preexisting: list[str], expected_new: str) -> None:
    """The auto-increment math is the load-bearing piece of `create`;
    test it in isolation so the parametrization is readable."""
    from void_furnace.harness.cli import _next_version

    assert _next_version(preexisting) == expected_new


def test_create_with_custom_improvement_title(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """--improvement-title surfaces verbatim on the lineage edge for
    later human-readable retrieval."""
    harness_dir = _seed_with_v0(tmp_path)
    monkeypatch.setenv("VF_HARNESS_DIR", str(harness_dir))

    parser = build_parser()
    args = parser.parse_args(
        ["harness", "create", "--from", "v1", "--improvement-title", "tweak-coder-temp"]
    )
    rc = args.func(args)
    assert rc == 0
    data = lineage_mod.read()
    v2_edges = [e for e in data["edges"] if e["to"] == "v2"]
    assert len(v2_edges) == 1
    assert v2_edges[0]["improvement_title"] == "tweak-coder-temp"


# D-4 (iter-2 trim): test_create_does_not_register_duplicate_node was
# in the wrong file -- it tested lineage.add_node() in isolation and
# never called cmd_create. add_node's idempotency is covered by
# test_create_twice_in_succession_produces_v2_then_v3 already proving
# the create-path doesn't double-register, and the unit-test home for
# add_node is test_lineage.py.


# ---------------------------------------------------------------------
# M-2 (iter-2): numeric ordering of harness list, including v10+
# ---------------------------------------------------------------------


@pytest.mark.parametrize(
    "preexisting,expected_order",
    [
        # Lex sort breaks at v10 -- 'v10' < 'v2' lexicographically.
        # Numeric sort places v10 after v9 + before v11.
        (
            ["v0", "v1", "v2", "v3", "v4", "v5", "v6", "v7", "v8", "v9", "v10", "v11"],
            ["v0", "v1", "v2", "v3", "v4", "v5", "v6", "v7", "v8", "v9", "v10", "v11"],
        ),
        # Out-of-order input still emerges numerically sorted.
        (["v10", "v1", "v2"], ["v1", "v2", "v10"]),
        # Non-numeric directory name tails the list deterministically.
        (["v10", "v2", "v1-experimental", "v1"], ["v1", "v2", "v10", "v1-experimental"]),
    ],
)
def test_list_orders_versions_numerically_not_lex(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    preexisting: list[str],
    expected_order: list[str],
) -> None:
    """`harness list` MUST sort v<N> directories by integer N, not by
    string. Lex sort placed v10 between v1 and v2; bug surfaced once
    `harness create` shipped and operators could produce v10+.
    """
    harness_dir = tmp_path / "harness"
    harness_dir.mkdir()
    for v in preexisting:
        (harness_dir / v).mkdir()
    monkeypatch.setenv("VF_HARNESS_DIR", str(harness_dir))

    parser = build_parser()
    args = parser.parse_args(["harness", "list"])
    rc = args.func(args)
    assert rc == 0
    out = capsys.readouterr().out
    # Drop trailing markers like " (current)" / " (pending)" before
    # comparing -- we're asserting on order, not on marker text.
    seen = [line.split(" ", 1)[0] for line in out.strip().split("\n")]
    assert seen == expected_order


# ---------------------------------------------------------------------
# M-5 (iter-2): cross-boundary round-trip (create -> checkout ->
# iteration_start). Plan §M6 done-when explicitly calls this out and
# the iter-1 suite never exercised it.
# ---------------------------------------------------------------------


def test_create_then_checkout_then_iteration_start_stamps_new_version(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Full round-trip: create v2 from v1, checkout v2, then run
    `iteration start` and confirm the new SQLite row's
    harness_version_id is 'v2'.

    M-5: plan §M6 done-when: "Running the backfill script on a dev DB
    updates iteration rows; subsequent `iteration aggregate <id>`
    (Phase A CLI) succeeds with the new column populated." Iter 1's
    closest coverage stopped after asserting CURRENT-not-moved after
    create. This test crosses the harness-CLI -> iteration-CLI
    boundary so a future regression in either side (loader.current()
    cache, atomic_write_text breakage, iteration_start arg-drop) is
    caught here.
    """
    import argparse

    from void_furnace import main as main_module
    from void_furnace.state import State

    harness_dir = _seed_with_v0(tmp_path)
    monkeypatch.setenv("VF_HARNESS_DIR", str(harness_dir))
    # iteration_start writes state.db + ledgers; point all of those at
    # tmp_path so the test doesn't pollute the developer workstation.
    monkeypatch.setenv("VF_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setenv("VF_RUNS_DIR", str(tmp_path / "runs"))
    monkeypatch.setenv("VF_TELEMETRY_DIR", str(tmp_path / "telemetry"))
    monkeypatch.setenv("VF_LOCK_DIR", str(tmp_path / "lock"))

    # Suppress the gh/git version-capture round-trips so the test does
    # not depend on a working `gh` against the real target repo
    # (same shape as test_orchestrator.py's harness-integration tests).
    monkeypatch.setattr(main_module, "_capture_factory_version", lambda _root: "fakefac")
    monkeypatch.setattr(main_module, "_capture_target_version", lambda _repo: "faketgt")
    monkeypatch.setattr(main_module, "_capture_governance_sha", lambda _repo: "fakegov")

    parser = build_parser()

    # 1. harness create --from v1 -> v2 lands on disk; CURRENT stays v1.
    args = parser.parse_args(["harness", "create", "--from", "v1"])
    assert args.func(args) == 0
    assert (harness_dir / "v2").is_dir()
    assert (harness_dir / loader.CURRENT_POINTER).read_text(encoding="utf-8") == "v1\n"

    # 2. harness checkout v2 -> CURRENT flips.
    args = parser.parse_args(["harness", "checkout", "v2"])
    assert args.func(args) == 0
    assert (harness_dir / loader.CURRENT_POINTER).read_text(encoding="utf-8") == "v2\n"

    # 3. iteration start -> the row's harness_version_id is "v2"
    #    (NOT "v1" -- proving loader.current() re-reads CURRENT after
    #    checkout, per M5's D12 contract).
    start_args = argparse.Namespace(issues=[1], notes="m5-roundtrip", func=None)
    rc = main_module.cmd_iteration_start(start_args)
    assert rc == 0

    from void_furnace.config import Config

    config = Config.from_env()
    with State(config.db_path) as state:
        rows = state.iteration_list()
    assert len(rows) == 1
    assert rows[0]["harness_version_id"] == "v2"
    # iteration_get returns the same row with the same column populated
    # (the Phase A `iteration aggregate` CLI reads via this method).
    with State(config.db_path) as state:
        got = state.iteration_get(rows[0]["iteration_id"])
    assert got is not None
    assert got["harness_version_id"] == "v2"


# ---------------------------------------------------------------------
# Phase N iter-2: create_harness_version record_lineage kwarg
# ---------------------------------------------------------------------


def test_create_harness_version_default_writes_lineage(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Default ``record_lineage=True`` preserves CLI behavior.

    This pins the default so a future drift doesn't silently turn the
    CLI manual-create path into a no-lineage path.
    """
    from void_furnace.harness.cli import create_harness_version

    harness_dir = _seed_with_v0(tmp_path)
    monkeypatch.setenv("VF_HARNESS_DIR", str(harness_dir))
    before = lineage_mod.read()

    new_version, _new_dir, _fp = create_harness_version("v1", "default-records-lineage")
    assert new_version == "v2"

    after = lineage_mod.read()
    # New node + new edge present.
    assert {n["version"] for n in after["nodes"]} - {n["version"] for n in before["nodes"]} == {
        "v2"
    }
    v2_edges = [e for e in after["edges"] if e["to"] == "v2"]
    assert len(v2_edges) == 1
    assert v2_edges[0]["outcome"] == "created"
    assert v2_edges[0]["harness_origin"] == "manual"


def test_create_harness_version_record_lineage_false_skips_lineage(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``record_lineage=False`` must leave lineage.json untouched.

    Used by the Phase N autoresearch proposer so the promotion gate (N5)
    can be the sole writer of the disposition edge. Without this, a
    proposer-side patch-validation failure would orphan a ``created``
    node + edge with no matching on-disk directory.
    """
    from void_furnace.harness.cli import create_harness_version

    harness_dir = _seed_with_v0(tmp_path)
    monkeypatch.setenv("VF_HARNESS_DIR", str(harness_dir))
    before = lineage_mod.read()

    new_version, new_dir, _fp = create_harness_version(
        "v1",
        "autoresearch-fork",
        harness_origin="autoresearch",
        record_lineage=False,
    )

    # Directory + manifest still produced.
    assert new_version == "v2"
    assert new_dir.is_dir()
    assert (new_dir / "manifest.json").is_file()
    manifest = json.loads((new_dir / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["harness_origin"] == "autoresearch"

    # Lineage byte-for-byte unchanged.
    after = lineage_mod.read()
    assert after == before
