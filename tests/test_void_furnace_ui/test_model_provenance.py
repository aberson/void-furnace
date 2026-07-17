"""Tests for ``void_furnace_ui.services.model_provenance``.

The service joins the static :data:`state_graph.STEP_PROVENANCE` (action ->
role slot(s) + workflow module) with the LIVE harness model config
(``harness.loader.current()``). These tests point the loader at a hermetic
fixture harness dir via ``VF_HARNESS_DIR`` so the join is exercised end-to-end
without depending on which version is checked out on the build host, and
without needing any provider credentials (``load`` uses ``validate_env=False``).

Covered:

  * split-critic config -> ``validate`` fans out to two model rows
    (primary + adversarial), ``auto-merge`` is mechanical (no role), and the
    active version string is surfaced;
  * unified-validator config -> ``validate`` collapses to a single row;
  * a config missing every ``validate`` role -> the unconfigured-note row
    (a real config gap surfaced, not hidden);
  * every dispatched action appears at least once (service-level drift guard).
"""

from __future__ import annotations

from pathlib import Path

import pytest

from void_furnace_ui.services import model_provenance
from void_furnace_ui.services.model_provenance import (
    MECHANICAL_NOTE,
    NA,
    UNCONFIGURED_NOTE,
    build_provenance_rows,
)
from void_furnace_ui.services.state_graph import TRANSITION_ACTIONS

_PROMPT_ROLES = ("coder", "critic", "retro", "triage")

_SPLIT_MODELS_TOML = """
[roles.triage]
provider = "anthropic_cli"
model_id = "claude-sonnet-4-6"

[roles.coder]
provider = "anthropic_cli"
model_id = "claude-sonnet-4-6"

[roles.validator_primary]
provider = "anthropic_cli"
model_id = "claude-sonnet-4-6"

[roles.validator_adversarial]
provider = "deepseek"
model_id = "deepseek-chat"

[roles.retro]
provider = "ollama"
model_id = "llama3.1:8b"

[roles.replay]
provider = "anthropic_cli"
model_id = "claude-sonnet-4-6"
"""

_UNIFIED_MODELS_TOML = """
[roles.triage]
provider = "anthropic_cli"
model_id = "claude-sonnet-4-6"

[roles.coder]
provider = "anthropic_cli"
model_id = "claude-sonnet-4-6"

[roles.validator]
provider = "anthropic_cli"
model_id = "claude-sonnet-4-6"
"""

# No validator slot at all -- a legal config (no slot is mandatory) that leaves
# the `validate` action with no role in the loaded harness.
_NO_VALIDATOR_MODELS_TOML = """
[roles.triage]
provider = "anthropic_cli"
model_id = "claude-sonnet-4-6"

[roles.coder]
provider = "anthropic_cli"
model_id = "claude-sonnet-4-6"
"""


def _make_harness(tmp_path: Path, version: str, models_toml: str) -> Path:
    """Build a minimal on-disk harness dir and return its root.

    Writes ``CURRENT`` -> ``version``, the four bundled prompt files (so
    ``loader.load`` doesn't fall back), the given ``models.toml``, and a
    manifest. Mirrors the real ``harness/<version>/`` layout.
    """
    root = tmp_path / "harness"
    version_dir = root / version
    prompts_dir = version_dir / "prompts"
    prompts_dir.mkdir(parents=True)
    for role in _PROMPT_ROLES:
        (prompts_dir / f"{role}.md").write_text(f"{role} prompt\n", encoding="utf-8")
    (version_dir / "models.toml").write_text(models_toml, encoding="utf-8")
    (version_dir / "manifest.json").write_text(f'{{"version": "{version}"}}', encoding="utf-8")
    (root / "CURRENT").write_text(version, encoding="utf-8")
    return root


def _point_loader_at(monkeypatch: pytest.MonkeyPatch, root: Path) -> None:
    """Route ``harness.loader.current()`` at ``root`` for this test."""
    monkeypatch.setenv("VF_HARNESS_DIR", str(root))


def test_split_validator_fans_out_and_mechanical_merge(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Split-critic config: validate -> two model rows, auto-merge mechanical."""
    root = _make_harness(tmp_path, "vsplit", _SPLIT_MODELS_TOML)
    _point_loader_at(monkeypatch, root)

    version, rows = build_provenance_rows()
    assert version == "vsplit"

    by_step: dict[str, list[model_provenance.ProvenanceRow]] = {}
    for row in rows:
        by_step.setdefault(row.step, []).append(row)

    # Single-model steps map to their one role + model.
    assert by_step["triage"] == [
        model_provenance.ProvenanceRow(
            "triage", "triage", "anthropic_cli", "claude-sonnet-4-6", "workflows/triage.py"
        )
    ]
    assert by_step["implement"][0].model == "claude-sonnet-4-6"
    assert by_step["implement"][0].code == "workflows/coder.py"
    # fix-pr shares the coder role + module.
    assert by_step["fix-pr"][0].role == "coder"
    assert by_step["fix-pr"][0].code == "workflows/coder.py"

    # validate fans out to BOTH split slots, in candidate order.
    validate = by_step["validate"]
    assert len(validate) == 2
    assert [r.role for r in validate] == ["validator_primary", "validator_adversarial"]
    assert [r.provider for r in validate] == ["anthropic_cli", "deepseek"]
    assert [r.model for r in validate] == ["claude-sonnet-4-6", "deepseek-chat"]

    # auto-merge is mechanical: no role/provider, the mechanical note, real module.
    merge = by_step["auto-merge"]
    assert len(merge) == 1
    assert merge[0].role == NA
    assert merge[0].provider == NA
    assert merge[0].model == MECHANICAL_NOTE
    assert merge[0].code == "workflows/auto_merge.py"


def test_unified_validator_collapses_to_single_row(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Unified-validator config: validate is one row, not two."""
    root = _make_harness(tmp_path, "vunified", _UNIFIED_MODELS_TOML)
    _point_loader_at(monkeypatch, root)

    _version, rows = build_provenance_rows()
    validate = [r for r in rows if r.step == "validate"]
    assert len(validate) == 1
    assert validate[0].role == "validator"
    assert validate[0].model == "claude-sonnet-4-6"


def test_missing_validate_role_surfaces_unconfigured_note(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A config with no validate role shows the unconfigured note, not mechanical.

    Distinguishes a genuine config gap (validate has candidate roles but none
    are assigned) from the legitimately-role-free auto-merge step.
    """
    root = _make_harness(tmp_path, "vbare", _NO_VALIDATOR_MODELS_TOML)
    _point_loader_at(monkeypatch, root)

    _version, rows = build_provenance_rows()
    validate = [r for r in rows if r.step == "validate"]
    assert len(validate) == 1
    assert validate[0].model == UNCONFIGURED_NOTE
    assert validate[0].role == NA
    # auto-merge stays the *mechanical* note (distinct from the gap note).
    merge = [r for r in rows if r.step == "auto-merge"]
    assert merge[0].model == MECHANICAL_NOTE


def test_every_transition_action_is_represented(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Every dispatched action appears in the table (service-level drift guard)."""
    root = _make_harness(tmp_path, "vsplit", _SPLIT_MODELS_TOML)
    _point_loader_at(monkeypatch, root)

    _version, rows = build_provenance_rows()
    assert {r.step for r in rows} == set(TRANSITION_ACTIONS)
