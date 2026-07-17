"""Runtime configuration sourced from environment variables.

All paths and repo identifiers can be overridden by env var; defaults
match the WSL2 production layout. Tests monkeypatch via the
`Config.from_env(overrides=...)` constructor.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

# Phase M Step M10: SSOT for the production-target repo string. Used by
# ``Config.from_env`` as the default ``target_repo`` AND by
# :func:`void_furnace.harness.compare.run_from_args` as the value the
# safety gate refuses to run against (compare must use a dedicated test
# target so its tick mutations do not race the live factory's PR loop).
PRODUCTION_TARGET_REPO: str = "aberson/void_furnace_calc"


@dataclass(frozen=True)
class Config:
    state_dir: Path
    runs_dir: Path
    telemetry_dir: Path
    lock_dir: Path
    factory_repo: str
    target_repo: str
    daily_budget_usd: float
    claude_bin: str
    # Phase 1.7 U1: absolute path to the cloned void_furnace repo. Default
    # matches the systemd unit's WorkingDirectory and bootstrap-vps.sh layout.
    # Override via VF_REPO_ROOT env var; tests inject tmp_path. Default
    # provided so existing Config(...) callers don't break.
    repo_root: Path = field(default_factory=lambda: Path("/home/factory/void_furnace"))

    @property
    def db_path(self) -> Path:
        return self.state_dir / "state.db"

    @property
    def cost_ledger_path(self) -> Path:
        return self.telemetry_dir / "cost_ledger.jsonl"

    @property
    def ticks_path(self) -> Path:
        return self.telemetry_dir / "ticks.jsonl"

    @property
    def iterations_path(self) -> Path:
        # V2 Phase A Step 2: iterations ledger sibling of cost_ledger.jsonl
        # + ticks.jsonl. Owned by IterationsLedger; one row per
        # iteration.start / iteration.end event (per I4 §3.1 schema).
        return self.telemetry_dir / "iterations.jsonl"

    @property
    def retros_path(self) -> Path:
        # Phase 1.8 R6: retro workflow ledger sibling of cost_ledger.jsonl
        # / ticks.jsonl / iterations.jsonl. One row per retro invocation
        # (outcome, model, token counts) so the operator can audit
        # whether the auto-retro fired -- even when Ollama was missing.
        return self.telemetry_dir / "retros.jsonl"

    @property
    def iteration_aggregates_dir(self) -> Path:
        # Phase 1.8 R6: per-iteration operator-facing artifacts (retro.md,
        # retro_skipped.md). Sibling of state_dir / telemetry_dir under
        # the substrate root (/var/lib/void_furnace/iteration-aggregates/
        # in production). Each iteration gets its own subdir at
        # `<this>/<iteration_id>/`.
        return self.state_dir.parent / "iteration-aggregates"

    @property
    def lockfile_path(self) -> Path:
        return self.lock_dir / "tick.pid"

    @property
    def heartbeat_path(self) -> Path:
        # H3 Inv 3: lives next to `tick.pid` so the same dir holds all
        # per-tick "is alive?" state; `_dashboard.sh` reads the file
        # path directly (operator substrate, not env-driven). Tests use
        # `config.heartbeat_path` so the VF_LOCK_DIR override picks up
        # the right tmp dir automatically.
        return self.lock_dir / "tick.heartbeat"

    @classmethod
    def from_env(cls, overrides: dict[str, str] | None = None) -> Config:
        env = dict(os.environ)
        if overrides:
            env.update(overrides)

        return cls(
            state_dir=Path(env.get("VF_STATE_DIR", "/var/lib/void_furnace/state")),
            runs_dir=Path(env.get("VF_RUNS_DIR", "/var/lib/void_furnace/runs")),
            telemetry_dir=Path(env.get("VF_TELEMETRY_DIR", "/var/lib/void_furnace/telemetry")),
            lock_dir=Path(env.get("VF_LOCK_DIR", "/var/lib/void_furnace/lock")),
            factory_repo=env.get("VF_FACTORY_REPO", "aberson/void_furnace"),
            target_repo=env.get("VF_TARGET_REPO", PRODUCTION_TARGET_REPO),
            daily_budget_usd=float(env.get("VF_DAILY_BUDGET_USD", "10.0")),
            claude_bin=env.get("VF_CLAUDE_BIN", "/home/factory/.local/bin/claude"),
            repo_root=Path(env.get("VF_REPO_ROOT", "/home/factory/void_furnace")),
        )

    def ensure_dirs(self) -> None:
        for d in (self.state_dir, self.runs_dir, self.telemetry_dir, self.lock_dir):
            d.mkdir(parents=True, exist_ok=True)
