"""CLI for the llama.cpp runtime config generator + lifecycle manager.

Phase OMR Step 1. Three subcommands, all read-only / generate-only (no
binary downloads, no model spawns):

- ``resolve <model_id> [--topology FILE]`` -- PRINT the fully-resolved
  ``llama-server`` command for a model (the dry-run path). The printed
  command always contains ``--jinja`` + the q8_0-class KV flags.
- ``gen-swap-config [--topology FILE] [--out FILE]`` -- generate the
  llama-swap ``config.yaml`` (the lifecycle manager config). Prints to
  stdout, or writes ``--out``.
- ``status [--topology FILE]`` -- read + print the live runtime status
  (resident model + ctx/batch from ``/props`` when reachable, plus the
  config-derived lifecycle mode / n-cpu-moe / KV type).

The default topology is ``scripts/llama_server/topology.toml`` (resolved
relative to THIS file, not cwd).

Run from the repo root:

    uv run python -m scripts.llama_server.cli resolve coder-30b
    uv run python -m scripts.llama_server.cli gen-swap-config --out /tmp/llama-swap.yaml
    uv run python -m scripts.llama_server.cli status

Stdlib only (argparse, pathlib).
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from scripts.llama_server.config import RuntimeTopology, TopologyConfigError, load_topology
from scripts.llama_server.llama_swap_config import render_llama_swap_yaml
from scripts.llama_server.status import RuntimeStatus, read_status

#: Default topology file shipped alongside this CLI.
DEFAULT_TOPOLOGY_PATH = Path(__file__).resolve().parent / "topology.toml"


def _load(topology_arg: str | None) -> RuntimeTopology:
    path = Path(topology_arg) if topology_arg else DEFAULT_TOPOLOGY_PATH
    return load_topology(path)


def _cmd_resolve(args: argparse.Namespace) -> int:
    topology = _load(args.topology)
    print(topology.resolve_command_str(args.model_id))
    return 0


def _cmd_gen_swap_config(args: argparse.Namespace) -> int:
    topology = _load(args.topology)
    yaml_text = render_llama_swap_yaml(topology)
    if args.out:
        out_path = Path(args.out)
        out_path.write_text(yaml_text, encoding="utf-8")
        print(f"wrote llama-swap config ({topology.lifecycle_mode} mode) to {out_path}")
    else:
        sys.stdout.write(yaml_text)
    return 0


def _format_status(status: RuntimeStatus) -> str:
    lines = [
        f"endpoint:       {status.endpoint}",
        f"server_up:      {status.server_up}",
        f"lifecycle_mode: {status.lifecycle_mode}",
        f"resident_model: {status.resident_model if status.resident_model else '(unknown)'}",
        f"ctx_size:       {_fmt(status.ctx_size)}",
        f"batch_size:     {_fmt(status.batch_size)}",
        f"ubatch_size:    {_fmt(status.ubatch_size)}",
        f"n_gpu_layers:   {_fmt(status.n_gpu_layers)}",
        f"n_cpu_moe:      {_fmt(status.n_cpu_moe)}",
        f"kv_cache_type:  {status.kv_cache_type if status.kv_cache_type else '(unknown)'}",
        f"sampled_at:     {status.sampled_at}",
    ]
    return "\n".join(lines)


def _fmt(value: int | None) -> str:
    return str(value) if value is not None else "(unknown)"


def _cmd_status(args: argparse.Namespace) -> int:
    topology = _load(args.topology)
    status = read_status(topology)
    print(_format_status(status))
    return 0


def _parse_args(argv: list[str] | None) -> argparse.Namespace:
    p = argparse.ArgumentParser(
        prog="llama_server",
        description="llama.cpp runtime config generator + lifecycle manager (Phase OMR).",
    )
    sub = p.add_subparsers(dest="command", required=True)

    p_resolve = sub.add_parser(
        "resolve",
        help="Print the fully-resolved llama-server command for a model (dry-run).",
    )
    p_resolve.add_argument("model_id", help="model_id from the topology's [models].")
    p_resolve.add_argument("--topology", default=None, help="Topology TOML (default: shipped).")
    p_resolve.set_defaults(func=_cmd_resolve)

    p_gen = sub.add_parser(
        "gen-swap-config",
        help="Generate the llama-swap config.yaml (the lifecycle manager config).",
    )
    p_gen.add_argument("--topology", default=None, help="Topology TOML (default: shipped).")
    p_gen.add_argument("--out", default=None, help="Write YAML here (default: stdout).")
    p_gen.set_defaults(func=_cmd_gen_swap_config)

    p_status = sub.add_parser(
        "status",
        help="Print the live runtime status (resident model + params).",
    )
    p_status.add_argument("--topology", default=None, help="Topology TOML (default: shipped).")
    p_status.set_defaults(func=_cmd_status)

    return p.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    """CLI entry point. Returns 0 on success, 2 on a config/usage error."""
    args = _parse_args(argv)
    try:
        result: int = args.func(args)
    except TopologyConfigError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    return result


if __name__ == "__main__":  # pragma: no cover -- exercised via tests
    raise SystemExit(main())
