"""Tests for ``systemd/void_furnace_ui.service`` (Phase 1.7 U3).

Parses the unit file via ``configparser`` and asserts load-bearing
invariants. The biggest of these is the PATH cross-check against
``systemd/void_furnace.service``: drift in either unit's PATH caused a
real production crash on 2026-05-13 (validator's ``uv`` subprocess hit
``FileNotFoundError: 'uv'``). Same risk class applies to the UI's
subprocess descendants — see the comment block in
``systemd/void_furnace_ui.service``.

The substrate-level verification (does the unit actually start? does
``systemctl is-active`` go green? does ``http://localhost:8502`` answer?)
lives in Step U4's operator UAT. This file is the unit-test-time
tripwire only.
"""

from __future__ import annotations

import configparser
import re
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
UI_UNIT = REPO_ROOT / "systemd" / "void_furnace_ui.service"
FACTORY_UNIT = REPO_ROOT / "systemd" / "void_furnace.service"


def _load_unit(path: Path) -> configparser.ConfigParser:
    """Parse a systemd unit file as INI.

    systemd's unit-file grammar is INI-compatible enough for
    configparser when interpolation is disabled (``%`` is a systemd
    specifier, not a Python interpolation token) and ``strict=False``
    tolerates duplicate keys (rare in our files but legal in systemd).
    """
    parser = configparser.ConfigParser(strict=False, interpolation=None)
    parser.read(path, encoding="utf-8")
    return parser


_PATH_RE = re.compile(r'^Environment\s*=\s*"?(PATH=[^"\n]+)"?\s*$', re.MULTILINE)


def _extract_path_env_line(path: Path) -> str:
    """Return the ``PATH=...`` value from a unit's ``Environment="PATH=..."`` line.

    configparser collapses the surrounding quotes and re-emits the value
    in a way that's lossy for cross-file equality checks; reading the
    raw file bytes and regex-matching the directive is the only way to
    compare BYTE-FOR-BYTE.
    """
    text = path.read_text(encoding="utf-8")
    match = _PATH_RE.search(text)
    assert match is not None, f'no Environment="PATH=..." line found in {path}'
    return match.group(1)


def test_unit_file_exists() -> None:
    assert UI_UNIT.is_file(), f"expected unit file at {UI_UNIT}"


def test_service_type_is_simple() -> None:
    """Type=simple — NOT oneshot. See unit-file comment for V1 substrate finding."""
    parser = _load_unit(UI_UNIT)
    assert parser.get("Service", "Type") == "simple"


def test_service_runs_as_factory_user_and_group() -> None:
    parser = _load_unit(UI_UNIT)
    assert parser.get("Service", "User") == "factory"
    assert parser.get("Service", "Group") == "factory"


def test_environment_file_is_factory_secrets() -> None:
    parser = _load_unit(UI_UNIT)
    assert parser.get("Service", "EnvironmentFile") == "/etc/void_furnace/secrets.env"


def test_path_environment_matches_factory_unit_byte_for_byte() -> None:
    """The UI unit's ``Environment="PATH=..."`` MUST equal the factory
    unit's PATH byte-for-byte. Drift caused a real crash on 2026-05-13
    (validator's ``uv`` subprocess hit FileNotFoundError). The UI shares
    the same risk class — operator-triggered actions subprocess gh, git,
    uv, claude.
    """
    ui_path = _extract_path_env_line(UI_UNIT)
    factory_path = _extract_path_env_line(FACTORY_UNIT)
    assert ui_path == factory_path, (
        f"PATH drift between systemd units:\n"
        f"  void_furnace_ui.service: {ui_path!r}\n"
        f"  void_furnace.service:    {factory_path!r}"
    )


def test_exec_start_has_required_streamlit_flags() -> None:
    """ExecStart must contain every load-bearing Streamlit flag.

    configparser folds the systemd ``\\``-continuation lines into a
    single value with newlines preserved; substring checks survive that
    folding.
    """
    parser = _load_unit(UI_UNIT)
    exec_start = parser.get("Service", "ExecStart")
    expected_fragments = (
        "streamlit run src/void_furnace_ui/app.py",
        "--extra ui",
        "--server.address 127.0.0.1",
        "--server.port 8502",
        "--server.headless true",
        "--server.fileWatcherType none",
        "--browser.gatherUsageStats false",
    )
    for fragment in expected_fragments:
        assert fragment in exec_start, (
            f"ExecStart missing required fragment {fragment!r}:\n{exec_start}"
        )


def test_unit_after_mentions_network_and_factory_timer() -> None:
    """[Unit] After= must declare both network.target and void_furnace.timer
    so the UI starts at a sensible point in the boot sequence and after
    the factory timer's own unit has been parsed by systemd.
    """
    parser = _load_unit(UI_UNIT)
    after = parser.get("Unit", "After")
    assert "network.target" in after
    assert "void_furnace.timer" in after


def test_unit_does_not_require_factory_timer() -> None:
    """The UI MUST work when the factory timer is paused (issue #32).
    Requires=void_furnace.timer would couple their lifecycles — wrong.
    Accept either: (a) no ``Requires=`` key at all, or (b) a ``Requires=``
    that does NOT mention ``void_furnace.timer``.
    """
    parser = _load_unit(UI_UNIT)
    if not parser.has_option("Unit", "Requires"):
        return
    requires = parser.get("Unit", "Requires")
    assert "void_furnace.timer" not in requires, (
        "Requires=void_furnace.timer couples the UI to the factory timer; "
        "UI must work when timer is paused (issue #32)."
    )


def test_unit_wanted_by_multi_user_target() -> None:
    parser = _load_unit(UI_UNIT)
    assert parser.get("Install", "WantedBy") == "multi-user.target"


def test_restart_on_failure_with_backoff() -> None:
    parser = _load_unit(UI_UNIT)
    assert parser.get("Service", "Restart") == "on-failure"
    # RestartSec is an integer-seconds value or a systemd time string;
    # we just assert it's set so a tight restart-loop can't develop.
    assert parser.get("Service", "RestartSec")
