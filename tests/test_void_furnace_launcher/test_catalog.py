"""Catalog schema + YAML round-trip + validation."""

from __future__ import annotations

from pathlib import Path

import pytest

from void_furnace_launcher.catalog import (
    ALLOWED_OBSERVABILITY,
    ArgSpec,
    Catalog,
    CommandEntry,
    _entry_to_dict,
    default_catalog_path,
    default_help_path,
    load_catalog,
    load_command_help,
    save_catalog,
)


def _entry(**overrides: object) -> CommandEntry:
    defaults: dict[str, object] = {
        "id": "test-cmd",
        "icon": "🔧",
        "title": "Test command",
        "description": "Does a thing",
        "command": "echo hello",
        "category": "Misc",
        # ML3 (#122): every CommandEntry built in tests must declare a
        # real observability category — the validate() gate rejects "".
        "observability": "subprocess-output",
    }
    defaults.update(overrides)
    return CommandEntry(**defaults)  # type: ignore[arg-type]


def test_validate_passes_for_minimal_entry() -> None:
    _entry().validate()


def test_validate_rejects_blank_id() -> None:
    with pytest.raises(ValueError, match="id"):
        _entry(id="").validate()


def test_validate_rejects_blank_command() -> None:
    with pytest.raises(ValueError, match="command"):
        _entry(command="   \n").validate()


def test_placeholder_names_finds_braces() -> None:
    entry = _entry(
        command="gh issue view {N} -R {repo}",
        arguments=(ArgSpec(name="N"), ArgSpec(name="repo")),
    )
    assert entry.placeholder_names() == ("N", "repo")
    entry.validate()


def test_validate_rejects_missing_argspec() -> None:
    with pytest.raises(ValueError, match="no matching ArgSpec"):
        _entry(command="echo {N}").validate()


def test_validate_rejects_extra_argspec() -> None:
    with pytest.raises(ValueError, match="no placeholder"):
        _entry(command="echo hello", arguments=(ArgSpec(name="N"),)).validate()


def test_catalog_validate_rejects_duplicate_ids() -> None:
    cat = Catalog(entries=(_entry(id="dup"), _entry(id="dup")))
    with pytest.raises(ValueError, match="duplicate"):
        cat.validate()


def test_catalog_categories_preserves_order() -> None:
    cat = Catalog(
        entries=(
            _entry(id="a", category="Z"),
            _entry(id="b", category="A"),
            _entry(id="c", category="Z"),
        )
    )
    assert cat.categories() == ("Z", "A")


def test_yaml_round_trip_preserves_entries(tmp_path: Path) -> None:
    original = Catalog(
        entries=(
            _entry(
                id="cmd-a",
                command="gh issue view {N}",
                arguments=(ArgSpec(name="N", hint="issue number"),),
                tags=("gh", "issues"),
                keep_open=True,
                confirm=False,
            ),
            _entry(
                id="cmd-b",
                command="rm -rf /tmp/foo",
                category="Substrate ops",
                keep_open=False,
                confirm=True,
            ),
        )
    )
    path = tmp_path / "catalog.yaml"
    save_catalog(path, original)
    reloaded = load_catalog(path)
    assert reloaded == original


def test_load_missing_file_is_empty(tmp_path: Path) -> None:
    assert load_catalog(tmp_path / "missing.yaml") == Catalog()


def test_load_empty_file_is_empty(tmp_path: Path) -> None:
    p = tmp_path / "empty.yaml"
    p.write_text("", encoding="utf-8")
    assert load_catalog(p) == Catalog()


def test_load_rejects_non_list_top_level(tmp_path: Path) -> None:
    p = tmp_path / "bad.yaml"
    p.write_text("name: foo\n", encoding="utf-8")
    with pytest.raises(ValueError, match="top-level YAML must be a list"):
        load_catalog(p)


def test_find_returns_entry_or_none() -> None:
    cat = Catalog(entries=(_entry(id="x"), _entry(id="y")))
    found = cat.find("x")
    assert found is not None and found.id == "x"
    assert cat.find("missing") is None


def test_default_catalog_path_points_at_repo_root() -> None:
    path = default_catalog_path()
    assert path.name == "catalog.yaml"
    assert path.parent.name == "operator-launcher"


def test_seeded_catalog_loads_and_validates() -> None:
    """The catalog.yaml shipped with the repo must always be valid.

    Acts as a CI-time canary for catalog edits — a broken hand-edit
    fails this test before the launcher tries to load it at runtime.
    """
    path = default_catalog_path()
    if not path.exists():
        pytest.skip("seeded catalog not present in this checkout")
    catalog = load_catalog(path)
    catalog.validate()
    assert len(catalog.entries) > 0


# ─────────────────────────────────────────────────────────────────────
# Phase 2.0 (L0): widget type + tempfile-substitution schema additions.
# ─────────────────────────────────────────────────────────────────────


def test_argspec_defaults_for_new_fields() -> None:
    spec = ArgSpec(name="x")
    assert spec.type == "text_input"
    assert spec.to_tempfile is False


def test_argspec_validate_rejects_unknown_type() -> None:
    with pytest.raises(ValueError, match=r"text_input.*text_area"):
        ArgSpec(name="x", type="slider").validate()


def test_argspec_validate_accepts_text_area() -> None:
    # No exception.
    ArgSpec(name="x", type="text_area").validate()


def test_yaml_roundtrip_preserves_new_fields(tmp_path: Path) -> None:
    """An entry with non-default type + to_tempfile must round-trip."""
    original = Catalog(
        entries=(
            _entry(
                id="submit-issue",
                command="echo {body}",
                arguments=(
                    ArgSpec(
                        name="body",
                        hint="issue body",
                        type="text_area",
                        to_tempfile=True,
                    ),
                ),
            ),
        )
    )
    path = tmp_path / "catalog.yaml"
    save_catalog(path, original)
    reloaded = load_catalog(path)
    assert reloaded == original


def test_entry_to_dict_omits_new_fields_at_default() -> None:
    """Default-shaped ArgSpec serializes without type/to_tempfile keys.

    Load-bearing: the 22 catalog entries shipped today don't declare
    these fields. If serialization emitted them at default, every UI
    save would diff the whole catalog file.
    """
    entry = _entry(
        command="echo {N}",
        arguments=(ArgSpec(name="N", hint="issue number"),),
    )
    serialized = _entry_to_dict(entry)
    args_dict = serialized["arguments"][0]
    assert "type" not in args_dict
    assert "to_tempfile" not in args_dict


def test_entry_to_dict_emits_new_fields_when_non_default() -> None:
    entry = _entry(
        command="echo {body}",
        arguments=(ArgSpec(name="body", type="text_area", to_tempfile=True),),
    )
    serialized = _entry_to_dict(entry)
    args_dict = serialized["arguments"][0]
    assert args_dict["type"] == "text_area"
    assert args_dict["to_tempfile"] is True


# ─────────────────────────────────────────────────────────────────────
# ML3 (#122): observability classification field — load-time gate +
# YAML round-trip + acceptance of every category.
# ─────────────────────────────────────────────────────────────────────


def test_allowed_observability_has_exactly_six_categories() -> None:
    """Plan §6 D6 freezes the 6-category taxonomy. Guard rail to surface
    silent additions/removals to either side of the producer-consumer
    relationship.
    """
    assert len(ALLOWED_OBSERVABILITY) == 6
    assert set(ALLOWED_OBSERVABILITY) == {
        "flow",
        "health",
        "filesystem",
        "subprocess-output",
        "substrate-state-change",
        "none-by-design",
    }


def test_validate_rejects_empty_observability() -> None:
    """The dataclass default of '' must surface as a load-time error so
    a hand-edited catalog entry missing the field can't reach production.
    """
    with pytest.raises(ValueError, match="observability"):
        _entry(observability="").validate()


def test_validate_rejects_out_of_set_observability() -> None:
    """Typo / synonym / new-but-undeclared category must be rejected by
    the load-time gate. The package-uat validator carries the parallel
    PowerShell-side check.
    """
    with pytest.raises(ValueError, match="observability"):
        _entry(observability="bogus").validate()


@pytest.mark.parametrize("category", list(ALLOWED_OBSERVABILITY))
def test_validate_accepts_each_allowed_observability(category: str) -> None:
    """All 6 allowed categories must pass validate() — paired with the
    runner.OBSERVABILITY_FOOTERS assertion that the same set has footer
    text. If you add a category, both sides update OR this test breaks.
    """
    _entry(observability=category).validate()


def test_load_catalog_rejects_missing_observability(tmp_path: Path) -> None:
    """Production load path: a hand-edit dropping the observability field
    fails the launcher's own load gate (per `code-quality.md § "New
    components require an integration test through the production caller"`).
    """
    path = tmp_path / "bad.yaml"
    path.write_text(
        "- id: x\n"
        "  icon: '🔧'\n"
        "  title: t\n"
        "  description: d\n"
        "  command: 'echo hi'\n"
        "  category: Misc\n"
        "  keep_open: true\n"
        "  confirm: false\n",
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="observability"):
        load_catalog(path)


def test_load_catalog_rejects_out_of_set_observability(tmp_path: Path) -> None:
    path = tmp_path / "bad.yaml"
    path.write_text(
        "- id: x\n"
        "  icon: '🔧'\n"
        "  title: t\n"
        "  description: d\n"
        "  command: 'echo hi'\n"
        "  category: Misc\n"
        "  keep_open: true\n"
        "  confirm: false\n"
        "  observability: bogus\n",
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="observability"):
        load_catalog(path)


def test_yaml_round_trip_preserves_observability(tmp_path: Path) -> None:
    original = Catalog(
        entries=(
            _entry(id="a", observability="flow"),
            _entry(id="b", observability="substrate-state-change"),
        )
    )
    path = tmp_path / "catalog.yaml"
    save_catalog(path, original)
    reloaded = load_catalog(path)
    assert reloaded == original
    assert reloaded.entries[0].observability == "flow"
    assert reloaded.entries[1].observability == "substrate-state-change"


def test_seeded_catalog_every_entry_has_observability() -> None:
    """Production-caller integration: the shipped operator-launcher catalog
    has all ~60 entries classified post-ML3. If a future hand-edit drops
    or invalidates the field, load_catalog raises and this guard catches
    it before runtime.
    """
    path = default_catalog_path()
    if not path.exists():
        pytest.skip("seeded catalog not present in this checkout")
    catalog = load_catalog(path)
    assert catalog.entries, "seeded catalog must have entries"
    for entry in catalog.entries:
        assert entry.observability in ALLOWED_OBSERVABILITY, (
            f"{entry.id}: observability {entry.observability!r} not in allowed set"
        )


def test_seeded_catalog_roundtrips_without_new_field_emission(tmp_path: Path) -> None:
    """Real catalog.yaml round-trips equal across save+load.

    The L1 submit-issue-target entry is the first catalog row to use
    non-default ``type``/``to_tempfile``, so the previous belt-and-suspenders
    line-content assertions ("``type:`` not in saved_text") were dropped
    when L1 landed. Equality on the structured Catalog object is the
    durable round-trip invariant; YAML literal-line checks become wrong
    as soon as any entry uses a non-default field, which is exactly the
    point of the L0 schema.
    """
    path = default_catalog_path()
    if not path.exists():
        pytest.skip("seeded catalog not present in this checkout")
    original = load_catalog(path)
    out_path = tmp_path / "roundtrip.yaml"
    save_catalog(out_path, original)
    reloaded = load_catalog(out_path)
    assert reloaded == original


# ─────────────────────────────────────────────────────────────────────
# ML3 (#122) iter-2: load-layer coverage for YAML null + empty-string
# observability values, plus case/whitespace strictness of the validate
# gate. Iter-1 review surfaced these as Medium gaps — the load path
# silently routed `null` through ``str(None) → 'None'`` (out-of-set
# branch) but no test locked that contract, and the gate's case-
# sensitivity was implicit.
# ─────────────────────────────────────────────────────────────────────


def test_load_catalog_rejects_yaml_null_observability(tmp_path: Path) -> None:
    """``observability:`` (bare) parses as YAML null. The dict-loader
    converts via ``str(None) → 'None'`` which fails the out-of-set
    branch in ``validate()``. Lock the contract so any future loader
    rewrite that special-cases ``None`` has to update this test too.
    """
    path = tmp_path / "bad.yaml"
    path.write_text(
        "- id: x\n"
        "  icon: '🔧'\n"
        "  title: t\n"
        "  description: d\n"
        "  command: 'echo hi'\n"
        "  category: Misc\n"
        "  keep_open: true\n"
        "  confirm: false\n"
        "  observability:\n",
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="observability"):
        load_catalog(path)


def test_load_catalog_rejects_empty_string_observability(tmp_path: Path) -> None:
    """``observability: ""`` reaches ``validate()`` as the literal empty
    string, hitting the dedicated empty-check branch (distinct from the
    YAML-null path above). Both paths must raise.
    """
    path = tmp_path / "bad.yaml"
    path.write_text(
        "- id: x\n"
        "  icon: '🔧'\n"
        "  title: t\n"
        "  description: d\n"
        "  command: 'echo hi'\n"
        "  category: Misc\n"
        "  keep_open: true\n"
        "  confirm: false\n"
        '  observability: ""\n',
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="observability"):
        load_catalog(path)


@pytest.mark.parametrize("value", ["FLOW", "Flow", "flow ", " flow", "flow\t"])
def test_validate_is_case_sensitive_and_whitespace_strict(value: str) -> None:
    """The observability gate matches by exact string membership in
    ``ALLOWED_OBSERVABILITY``. Case-folded variants and leading/trailing
    whitespace must be rejected — a YAML hand-edit that drops in ``Flow``
    or pastes ``flow `` with a stray trailing space should not silently
    pass through. The parallel PowerShell-side gate in
    ``.claude/skills/package-uat/validate.ps1`` carries the same
    strictness.
    """
    with pytest.raises(ValueError, match="observability"):
        _entry(observability=value).validate()


# ─────────────────────────────────────────────────────────────────────
# Phase N N9: Autoresearch launcher catalog entries.
#
# Six entries under a new "Autoresearch" category wrapping the
# `void_furnace autoresearch <subcmd>` CLI from N8. Carries ML3
# observability tags per plan §2 taxonomy (propose / approve / reject =
# filesystem; pause / resume / status = health). Arg validation is
# enforced Python-side via ArgSpec.validate_pattern (per ArgSpec
# docstring on the bypass-the-PowerShell-regex risk).
# ─────────────────────────────────────────────────────────────────────


_AUTORESEARCH_IDS: tuple[str, ...] = (
    "autoresearch-propose",
    "autoresearch-approve",
    "autoresearch-reject",
    "autoresearch-pause",
    "autoresearch-resume",
    "autoresearch-status",
)

_AUTORESEARCH_OBSERVABILITY: dict[str, str] = {
    "autoresearch-propose": "filesystem",
    "autoresearch-approve": "filesystem",
    "autoresearch-reject": "filesystem",
    "autoresearch-pause": "health",
    "autoresearch-resume": "health",
    "autoresearch-status": "health",
}


def _load_seeded_or_skip() -> Catalog:
    path = default_catalog_path()
    if not path.exists():
        pytest.skip("seeded catalog not present in this checkout")
    return load_catalog(path)


def test_seeded_catalog_has_autoresearch_category() -> None:
    """Plan §5.4 + N9 §Files: a new 'Autoresearch' category must appear
    in the catalog. Production caller — load_catalog already validates;
    this guards against the category being renamed/dropped.
    """
    catalog = _load_seeded_or_skip()
    assert "Autoresearch" in catalog.categories()


def test_seeded_catalog_has_six_autoresearch_entries() -> None:
    """Plan §5.4 table: exactly 6 entries — propose / approve / reject /
    pause / resume / status. Lock the count so silent additions or
    drops surface.
    """
    catalog = _load_seeded_or_skip()
    ar = tuple(e for e in catalog.entries if e.category == "Autoresearch")
    assert len(ar) == 6
    assert {e.id for e in ar} == set(_AUTORESEARCH_IDS)


@pytest.mark.parametrize("entry_id", list(_AUTORESEARCH_IDS))
def test_autoresearch_entry_validates(entry_id: str) -> None:
    """Each of the 6 autoresearch entries must pass CommandEntry.validate()
    (the production load gate). Covers placeholder ↔ ArgSpec consistency,
    observability gate, and ArgSpec.validate_pattern compilability.
    """
    catalog = _load_seeded_or_skip()
    entry = catalog.find(entry_id)
    assert entry is not None, f"{entry_id} missing from catalog"
    entry.validate()


@pytest.mark.parametrize("entry_id,expected", sorted(_AUTORESEARCH_OBSERVABILITY.items()))
def test_autoresearch_entry_observability_tag(entry_id: str, expected: str) -> None:
    """Plan §5.4: the 3 mutating entries (propose / approve / reject) tag
    as filesystem (write Improvement records); the 3 read/control entries
    (pause / resume / status) tag as health (surface in the operator
    dashboard).
    """
    catalog = _load_seeded_or_skip()
    entry = catalog.find(entry_id)
    assert entry is not None
    assert entry.observability == expected
    assert entry.observability in ALLOWED_OBSERVABILITY


def test_autoresearch_approve_arg_is_validated_ulid() -> None:
    """Plan §5.4 table: autoresearch-approve must take a proposal_id arg
    with `^[0-9A-Z]{26}$` ULID validation. The Python-side regex closes
    the subexpression-injection hole that a PowerShell-only -notmatch
    check would leave open (per ArgSpec.validate docstring).
    """
    catalog = _load_seeded_or_skip()
    entry = catalog.find("autoresearch-approve")
    assert entry is not None
    assert len(entry.arguments) == 1
    arg = entry.arguments[0]
    assert arg.name == "proposal_id"
    assert arg.validate_pattern == "^[0-9A-Z]{26}$"
    # Sanity: a real ULID-shaped value matches; obviously-malformed ones don't.
    import re as _re

    assert _re.fullmatch(arg.validate_pattern, "01ARZ3NDEKTSV4RRFFQ69G5FAV") is not None
    assert _re.fullmatch(arg.validate_pattern, "lowercase-not-ulid-shaped12") is None
    assert _re.fullmatch(arg.validate_pattern, "short") is None


def test_autoresearch_reject_args_include_ulid_and_reason() -> None:
    """Plan §5.4 table: autoresearch-reject takes proposal_id (ULID-
    validated) + reason (free-text). The reason field uses text_area
    because rejection rationale is typically multi-line; no regex pattern
    (free text is the point).
    """
    catalog = _load_seeded_or_skip()
    entry = catalog.find("autoresearch-reject")
    assert entry is not None
    assert len(entry.arguments) == 2
    pid, reason = entry.arguments
    assert pid.name == "proposal_id"
    assert pid.validate_pattern == "^[0-9A-Z]{26}$"
    assert reason.name == "reason"
    assert reason.validate_pattern is None
    assert reason.type == "text_area"


@pytest.mark.parametrize(
    "entry_id",
    ["autoresearch-propose", "autoresearch-pause", "autoresearch-resume", "autoresearch-status"],
)
def test_autoresearch_arg_free_entries_take_no_args(entry_id: str) -> None:
    """Plan §5.4 table: propose / pause / resume / status take no arguments.
    Defending against accidental ArgSpec drift if a future edit copies
    the approve/reject shape over a no-arg entry.
    """
    catalog = _load_seeded_or_skip()
    entry = catalog.find(entry_id)
    assert entry is not None
    assert entry.arguments == ()
    assert entry.placeholder_names() == ()


@pytest.mark.parametrize("entry_id", list(_AUTORESEARCH_IDS))
def test_autoresearch_entry_uses_factory_wsl_invocation(entry_id: str) -> None:
    """All 6 entries wrap the canonical iteration-style invocation that
    self-elevates through ``systemd-run --uid=factory`` and loads
    ``/etc/void_furnace/secrets.env`` so ``CLAUDE_CODE_OAUTH_TOKEN`` is
    in the environment for the proposer's claude CLI call. Direct
    ``wsl -u factory -- bash -lc`` does NOT load the EnvironmentFile,
    leaving claude unauthenticated (substrate-only bug surfaced on the
    2026-05-30 first-propose attempt).
    """
    catalog = _load_seeded_or_skip()
    entry = catalog.find(entry_id)
    assert entry is not None
    assert "wsl -d Ubuntu -u root" in entry.command
    assert "systemd-run --uid=factory --gid=factory" in entry.command
    assert "EnvironmentFile=/etc/void_furnace/secrets.env" in entry.command
    assert "uv run void_furnace autoresearch" in entry.command
    assert "cd /home/factory/void_furnace" in entry.command


# ---------------------------------------------------------------------------
# J6 — triage-judge-run launcher entry (secrets-needing; wrapper load-bearing).
# ---------------------------------------------------------------------------


def test_triage_judge_run_entry_present_and_valid() -> None:
    """The J6 'Run triage judge' entry exists, validates, and is tagged with
    a valid observability category (flow — the verdicts surface on the Flow
    detail view). Production caller — load_catalog already validated it; this
    pins the id, the category, and a sane observability tag.
    """
    catalog = _load_seeded_or_skip()
    entry = catalog.find("triage-judge-run")
    assert entry is not None
    entry.validate()
    assert entry.category == "Triage judge"
    assert entry.observability == "flow"
    assert entry.observability in ALLOWED_OBSERVABILITY
    # No-arg run: classify + route sweep takes no parameters.
    assert entry.arguments == ()
    assert entry.placeholder_names() == ()


def test_triage_judge_run_uses_factory_wsl_invocation() -> None:
    """The entry is secrets-needing (the judge's claude CLI call requires
    CLAUDE_CODE_OAUTH_TOKEN from /etc/void_furnace/secrets.env), so it MUST
    wrap the canonical systemd-run --uid=factory + EnvironmentFile shape.
    A bare ``wsl -u factory -- bash -lc`` does NOT load the EnvironmentFile,
    leaving claude unauthenticated (the 2026-05-30 first-propose substrate
    bug). Mirrors test_autoresearch_entry_uses_factory_wsl_invocation.
    """
    catalog = _load_seeded_or_skip()
    entry = catalog.find("triage-judge-run")
    assert entry is not None
    assert "wsl -d Ubuntu -u root" in entry.command
    assert "systemd-run --uid=factory --gid=factory" in entry.command
    assert "EnvironmentFile=/etc/void_furnace/secrets.env" in entry.command
    assert "uv run void_furnace triage-judge run" in entry.command
    assert "cd /home/factory/void_furnace" in entry.command


# ---------------------------------------------------------------------------
# load_command_help — the ⓘ-tooltip wiki parser (launcher-commands.md).
# ---------------------------------------------------------------------------


def test_load_command_help_parses_bullets_and_skips_prose(tmp_path: Path) -> None:
    """Parses `- **title** (`id`) — text` bullets; ignores headers/prose."""
    p = tmp_path / "launcher-commands.md"
    p.write_text(
        "# Launcher commands\n\n"
        "Some intro prose, not a bullet.\n\n"
        "## Run factory\n\n"
        "- **Enable factory (On switch)** (`timer-enable`) — Turns the factory on.\n"
        "- **Pause factory** (`timer-pause`) — Turns the factory off.\n"
        "- a plain bullet with no id, ignored\n",
        encoding="utf-8",
    )
    out = load_command_help(p)
    assert out == {
        "timer-enable": "Turns the factory on.",
        "timer-pause": "Turns the factory off.",
    }


def test_load_command_help_missing_file_returns_empty(tmp_path: Path) -> None:
    assert load_command_help(tmp_path / "nope.md") == {}


def test_bundled_wiki_covers_every_catalog_entry() -> None:
    """Sync guard: every catalog entry has a plain-language wiki explanation.

    Adding a launcher command without a matching `launcher-commands.md` bullet
    leaves its ⓘ tooltip falling back to the terse description — this fails so
    the wiki stays in lockstep with the catalog.
    """
    catalog = _load_seeded_or_skip()
    help_map = load_command_help(default_help_path())
    missing = sorted(e.id for e in catalog.entries if e.id not in help_map)
    assert missing == [], f"catalog ids without a launcher-commands.md entry: {missing}"


# ---------------------------------------------------------------------------
# OSS-soak cost-rows: raw-tail-by-design (supersedes the #224 python3 guard).
#
# The #224 fix parsed `cost_ledger.jsonl` with an inline `python3 -c` one-liner
# wrapped in a brace-completeness filter (torn-JSONL tolerance). A later
# intentional change (`766240d`, "repair + v4-update the soak-evidence buttons")
# REPLACED that payload with a bare `tail -n 12` because the launcher's `{...}`
# placeholder parser choked on the python braces (see the entry's description) --
# raw JSON is now the accepted shape. This guards the current intent: the entry
# stays a bare tail and does NOT re-embed a `python3 -c` / `filter(None` payload
# (which would re-break the launcher placeholder parser).
# ---------------------------------------------------------------------------


def test_oss_soak_cost_rows_is_raw_tail_not_embedded_python() -> None:
    catalog = _load_seeded_or_skip()
    entry = catalog.find("oss-soak-4-cost-rows")
    assert entry is not None

    # Intentionally raw (766240d): a bare tail, no embedded parsing payload.
    assert "tail -n 12" in entry.command
    assert "python3 -c" not in entry.command
    assert "filter(None" not in entry.command
