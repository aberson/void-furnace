"""Tests for the llama-runtime systemd unit + installer script (Phase OMR Step 1).

Unit-test-time tripwires only (the substrate-level "does it start?"
verification lives in OMR Step 2's operator step). Asserts:
  - ``llama-swap.service`` parses + carries the load-bearing invariants
    (Type=simple, factory user, PATH matches the factory unit, NO secrets
    EnvironmentFile — the open loop is credential-free).
  - ``install-llama-runtime.sh`` passes ``bash -n`` (syntax check) and
    follows the substrate-invocation rule (no ``sudo bash`` recipe; the
    PowerShell ``wsl -u root`` form in its error/usage text).
"""

from __future__ import annotations

import configparser
import re
import shutil
import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent.parent
LLAMA_DIR = REPO_ROOT / "scripts" / "llama_server"
UNIT = LLAMA_DIR / "llama-swap.service"
INSTALL_SH = LLAMA_DIR / "install-llama-runtime.sh"
FACTORY_UNIT = REPO_ROOT / "systemd" / "void_furnace.service"

_PATH_RE = re.compile(r'^Environment\s*=\s*"?(PATH=[^"\n]+)"?\s*$', re.MULTILINE)


def _load_unit(path: Path) -> configparser.ConfigParser:
    parser = configparser.ConfigParser(strict=False, interpolation=None)
    parser.read(path, encoding="utf-8")
    return parser


def _extract_path_env_line(path: Path) -> str:
    text = path.read_text(encoding="utf-8")
    match = _PATH_RE.search(text)
    assert match is not None, f'no Environment="PATH=..." line found in {path}'
    return match.group(1)


# --- systemd unit -------------------------------------------------------


def test_unit_exists() -> None:
    assert UNIT.is_file(), f"expected unit at {UNIT}"


def test_unit_type_is_simple() -> None:
    """Type=simple — NOT oneshot (WSL2 + systemd 255 SIGTERMs oneshot)."""
    assert _load_unit(UNIT).get("Service", "Type") == "simple"


def test_unit_runs_as_factory() -> None:
    parser = _load_unit(UNIT)
    assert parser.get("Service", "User") == "factory"
    assert parser.get("Service", "Group") == "factory"


def test_unit_has_no_secrets_environment_file() -> None:
    """The open runtime is credential-free; it MUST NOT pull secrets.env.

    The whole point of the open loop is zero OAuth — the runtime needs no
    secret, so no EnvironmentFile=/etc/void_furnace/secrets.env.
    """
    parser = _load_unit(UNIT)
    if parser.has_option("Service", "EnvironmentFile"):
        env_file = parser.get("Service", "EnvironmentFile")
        assert "secrets.env" not in env_file


def test_unit_path_matches_factory_unit_byte_for_byte() -> None:
    """PATH drift caused a real crash on 2026-05-13. Keep them equal."""
    assert _extract_path_env_line(UNIT) == _extract_path_env_line(FACTORY_UNIT)


def test_unit_exec_start_runs_llama_swap_with_config() -> None:
    exec_start = _load_unit(UNIT).get("Service", "ExecStart")
    assert "llama-swap" in exec_start
    assert "--config" in exec_start


def test_unit_restart_on_failure() -> None:
    parser = _load_unit(UNIT)
    assert parser.get("Service", "Restart") == "on-failure"
    assert parser.get("Service", "RestartSec")


def test_unit_wanted_by_multi_user() -> None:
    assert _load_unit(UNIT).get("Install", "WantedBy") == "multi-user.target"


# --- installer script ---------------------------------------------------

_bash = shutil.which("bash")
_skip_no_bash = pytest.mark.skipif(_bash is None, reason="bash not on PATH")


def test_install_script_exists() -> None:
    assert INSTALL_SH.is_file(), f"expected {INSTALL_SH}"


@_skip_no_bash
def test_install_script_passes_bash_n() -> None:
    """`bash -n` syntax-checks the installer without running it."""
    assert _bash is not None  # mypy
    result = subprocess.run(
        [_bash, "-n", str(INSTALL_SH)],
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == 0, f"bash -n failed:\n{result.stderr}"


def test_install_script_has_strict_mode() -> None:
    text = INSTALL_SH.read_text(encoding="utf-8")
    assert "set -euo pipefail" in text


def test_install_script_requires_root() -> None:
    text = INSTALL_SH.read_text(encoding="utf-8")
    assert "EUID" in text and "exit 1" in text


def test_install_script_follows_substrate_invocation_rule() -> None:
    """The usage/error text must show the PowerShell `wsl -u root` form, and
    must not PRESCRIBE a `sudo bash <script>` recipe
    (.claude/rules/substrate-invocation.md). A comment that explicitly says
    "NOT sudo bash" is fine — only a recipe-shaped `sudo bash <path>` line
    is forbidden."""
    text = INSTALL_SH.read_text(encoding="utf-8")
    assert "wsl -d Ubuntu -u root -- bash" in text
    # Forbid a `sudo bash /path/to/script` recipe (the anti-pattern). The
    # rule-referencing comment ("NOT `sudo bash ...`") is allowed.
    recipe = re.search(r"sudo bash\s+/", text)
    assert recipe is None, f"install script prescribes a sudo-bash recipe: {recipe!r}"


def test_install_script_chowns_runtime_dir_to_factory() -> None:
    """The config is generated AS the factory user (runuser) but the mkdir
    runs as root; the runtime dir must be chowned to factory or the write
    fails with PermissionError (substrate-confirmed, OMR Step 2)."""
    text = INSTALL_SH.read_text(encoding="utf-8")
    assert 'chown factory:factory "${RUNTIME_DIR}"' in text


def test_install_script_does_not_auto_start_service() -> None:
    """The unit must be `enable`d but NOT `start`ed — binaries land in Step 2;
    starting before they exist would crash-loop the unit."""
    text = INSTALL_SH.read_text(encoding="utf-8")
    assert "systemctl enable llama-swap.service" in text
    # No unconditional `systemctl start` in the install path.
    assert "systemctl start llama-swap.service" not in re.sub(
        r"^\s*log .*$", "", text, flags=re.MULTILINE
    )
