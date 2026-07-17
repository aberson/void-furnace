"""Tests for ``scripts.llama_server.cli`` (Phase OMR Step 1).

Covers the dry-run path (``resolve`` prints the fully-resolved command,
incl. --jinja + q8_0), ``gen-swap-config`` (stdout + --out), ``status``,
and error handling on a malformed topology.
"""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from scripts.llama_server import cli

_TOML = """
[runtime]
lifecycle_mode = "keep-resident"

[defaults]
kv_cache_type = "q8_0"
n_cpu_moe = 24

[models.coder-30b]
gguf_path = "/models/coder.gguf"

[roles.coder]
model_id = "coder-30b"
"""


@pytest.fixture
def topology_file(tmp_path: Path) -> Path:
    p = tmp_path / "topology.toml"
    p.write_text(_TOML, encoding="utf-8")
    return p


# --- resolve (the dry-run path) -----------------------------------------


def test_resolve_prints_command_with_jinja_and_q8_0(
    topology_file: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    rc = cli.main(["resolve", "coder-30b", "--topology", str(topology_file)])
    assert rc == 0
    out = capsys.readouterr().out
    assert "--jinja" in out
    assert "q8_0" in out
    assert "--n-cpu-moe 24" in out
    assert out.startswith("llama-server --model /models/coder.gguf")


def test_resolve_unknown_model_errors(
    topology_file: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    rc = cli.main(["resolve", "nope", "--topology", str(topology_file)])
    assert rc == 2
    assert "unknown model_id" in capsys.readouterr().err


# --- gen-swap-config -----------------------------------------------------


def test_gen_swap_config_to_stdout(topology_file: Path, capsys: pytest.CaptureFixture[str]) -> None:
    rc = cli.main(["gen-swap-config", "--topology", str(topology_file)])
    assert rc == 0
    out = capsys.readouterr().out
    # lifecycle_mode is a HEADER COMMENT, not a live key (HIGH 2).
    assert "# lifecycle_mode: keep-resident" in out
    parsed = yaml.safe_load(out)
    assert "lifecycleMode" not in parsed
    assert "coder-30b" in parsed["models"]
    # keep-resident preloads via the REAL hooks.on_startup.preload key.
    assert parsed["hooks"]["on_startup"]["preload"] == ["coder-30b"]
    # The backend cmd uses the ${PORT} macro, not a static port (HIGH 1).
    assert "--port ${PORT}" in parsed["models"]["coder-30b"]["cmd"]


def test_gen_swap_config_to_file(topology_file: Path, tmp_path: Path) -> None:
    out_file = tmp_path / "llama-swap.yaml"
    rc = cli.main(["gen-swap-config", "--topology", str(topology_file), "--out", str(out_file)])
    assert rc == 0
    parsed = yaml.safe_load(out_file.read_text(encoding="utf-8"))
    assert parsed["models"]["coder-30b"]["ttl"] == 0  # keep-resident


# --- status -------------------------------------------------------------


def test_status_runs_against_down_server(
    topology_file: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """status must not crash when the server is unreachable (real fetch,
    nothing listening on the configured port)."""
    rc = cli.main(["status", "--topology", str(topology_file)])
    assert rc == 0
    out = capsys.readouterr().out
    assert "lifecycle_mode: keep-resident" in out
    assert "server_up:" in out


# --- error handling ------------------------------------------------------


def test_malformed_topology_returns_2(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    bad = tmp_path / "bad.toml"
    bad.write_text('[defaults]\nkv_cache_type = "q4_0"\n[models.a]\ngguf_path="/a.gguf"\n', "utf-8")
    rc = cli.main(["resolve", "a", "--topology", str(bad)])
    assert rc == 2
    assert "unsafe for tool-calling" in capsys.readouterr().err


def test_default_topology_path_points_at_shipped_file() -> None:
    assert cli.DEFAULT_TOPOLOGY_PATH.name == "topology.toml"
    assert cli.DEFAULT_TOPOLOGY_PATH.is_file()
